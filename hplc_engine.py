import pandas as pd
import plotly.graph_objects as go
import csv
import itertools
import io
import math
from pathlib import Path
import unicodedata

# --- 物理单位换算：96dpi 标准下 1cm = 37.795px，导出 SVG/PNG 与屏显一致 ---
CM_TO_PX = 96 / 2.54

# --- 预设的顶刊/高级配色方案 ---
PALETTES = {
    "Pure Black (Single Color)": ["#000000"],
    "Nature (Colorblind Safe)": ["#0072B2", "#D55E00", "#009E73", "#F0E442", "#56B4E9", "#E69F00", "#CC79A7"],
    "Grayscale Cascade": ["#111111", "#444444", "#777777", "#AAAAAA", "#DDDDDD"],
    "Vibrant (For Screen)": ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2"]
}


def parse_csv_signals(source) -> list[dict]:
    """Parse one or more two-column chromatograms stored sequentially in a CSV."""
    if isinstance(source, (str, Path)):
        raw = Path(source).read_bytes()
    elif isinstance(source, bytes):
        raw = source
    elif hasattr(source, "getvalue"):
        raw = source.getvalue()
    else:
        raw = source.read()

    if isinstance(raw, str):
        text = raw
        raw = raw.encode("utf-8")
        detected_encoding = "utf-8"
    else:
        text = None
        detected_encoding = "utf-8"
        for encoding in ("utf-8-sig", "utf-16", "gb18030"):
            try:
                text = raw.decode(encoding)
                detected_encoding = encoding
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
        if text is None:
            text = raw.decode("utf-8", errors="replace")

    sample = "\n".join(line for line in text.splitlines()[:30] if line.strip())
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        delimiter = ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))

    def numeric_pair(row):
        if len(row) < 2:
            return None
        try:
            return float(row[0].strip()), float(row[1].strip())
        except (TypeError, ValueError):
            return None

    header_indexes = []
    for index, row in enumerate(rows):
        if len(row) < 2 or not row[0].strip() or not row[1].strip():
            continue
        if numeric_pair(row) is not None:
            continue
        next_index = index + 1
        while next_index < len(rows) and not any(cell.strip() for cell in rows[next_index]):
            next_index += 1
        if next_index < len(rows) and numeric_pair(rows[next_index]) is not None:
            header_indexes.append(index)

    signals = []
    for position, header_index in enumerate(header_indexes):
        end_index = header_indexes[position + 1] if position + 1 < len(header_indexes) else len(rows)
        block_rows = [row for row in rows[header_index + 1:end_index] if any(cell.strip() for cell in row)]
        points = [pair for row in block_rows if (pair := numeric_pair(row)) is not None]
        if not points:
            continue
        x_header = rows[header_index][0].strip()
        y_header = rows[header_index][1].strip()
        signals.append({
            "x_header": x_header,
            "y_header": y_header,
            "data": pd.DataFrame(points, columns=["min", "Intensity"]),
            "diagnostics": {
                "encoding": detected_encoding,
                "delimiter": delimiter,
                "skipped_rows": len(block_rows) - len(points),
            },
        })

    if signals:
        return signals

    # Preserve support for ordinary CSV files whose headers are not followed
    # immediately by a numeric row.
    fallback = pd.read_csv(io.StringIO(text), sep=delimiter)
    if fallback.shape[1] < 2:
        raise ValueError("CSV must contain at least two columns")
    x_header, y_header = str(fallback.columns[0]), str(fallback.columns[1])
    clean = pd.DataFrame({
        "min": pd.to_numeric(fallback.iloc[:, 0], errors="coerce"),
        "Intensity": pd.to_numeric(fallback.iloc[:, 1], errors="coerce"),
    }).dropna()
    if clean.empty:
        raise ValueError("No numeric chromatogram points were found")
    return [{
        "x_header": x_header,
        "y_header": y_header,
        "data": clean,
        "diagnostics": {
            "encoding": detected_encoding,
            "delimiter": delimiter,
            "skipped_rows": max(0, len(fallback) - len(clean)),
        },
    }]


def estimate_sample_label_margin(
    data_dict: dict,
    sample_label_position: str,
    sample_label_font_size: int
) -> int:
    """Estimate the side margin needed to keep full sample names inside exports."""
    if sample_label_position not in ("left", "right") or not data_dict:
        return 20

    def character_width_units(text: str) -> float:
        return sum(
            1.0 if unicodedata.east_asian_width(char) in ("W", "F") else 0.62
            for char in str(text)
        )

    longest_name_width = max(
        character_width_units(filename) * sample_label_font_size
        for filename in data_dict
    )
    return max(160, math.ceil(longest_name_width + 36))

def generate_plot(
    data_dict: dict, 
    palette_name: str = "Vibrant (For Screen)", 
    line_width: float = 2.0,
    y_offset: float = 0.0,
    x_range: tuple = None,
    show_legend: bool = True,
    show_y_axis: bool = True,
    x_title: str = "Time (min)",
    y_title: str = "Intensity",
    colored_regions: list = None,
    sample_label_position: str = "none",
    sample_label_font_size: int = 18,
    stack_mode_cm: bool = False,
    trace_height_cm: float = 1.0,
    stack_gap_cm: float = 0.4,
    bottom_padding_cm: float = 0.5,
    marker_font_size: int = 12,
    axis_line_width: float = 1.5,
    tick_font_size: int = 13,
    plot_width_cm: float = None,
    trace_colors: dict = None,
    peak_markers: list = None,
) -> go.Figure:
    """
    核心图表引擎：支持多文件、自动配色和瀑布流堆叠(Y-offset)。
    
    参数:
        data_dict: 字典格式，{ '文件名': DataFrame } 
        palette_name: 预设配色方案名称
        line_width: 线的粗细
        y_offset: 每增加一条线，Y轴自动向上平移的量 (mAu)
        stack_mode_cm: 启用厘米归一化堆叠（每条曲线等高、按物理厘米排布）
        trace_height_cm: 堆叠模式下每条曲线归一化后的高度（厘米）
        stack_gap_cm: 堆叠模式下相邻曲线基线的间距（厘米）
        bottom_padding_cm: 最下方曲线基线与 X 轴的距离（厘米）
        marker_font_size: 峰标记编号文字的字号
        axis_line_width: X 轴轴线与刻度线的粗细
        tick_font_size: X 轴刻度文字与轴标题的字号
        plot_width_cm: 绘图区（不含样品名边距）的物理宽度（厘米）
        trace_colors: { '文件名': '#rrggbb' } 自定义每条曲线的颜色
        peak_markers: [ { 'x': 保留时间, 'label': 编号文字 } ] 峰标记列表
        
    返回:
        fig: 渲染好的 plotly 图表对象。
    """
    fig = go.Figure()
    colored_regions = colored_regions or []
    trace_colors = trace_colors or {}
    peak_markers = peak_markers or []

    # 厘米归一化堆叠：每条曲线等高（默认 1cm），基线逐条上移
    slot_cm = trace_height_cm + stack_gap_cm
    
    # 获取选中的配色板，并使用 cycle 以防文件数超分配色数
    colors = PALETTES.get(palette_name, PALETTES["Vibrant (For Screen)"])
    color_cycle = itertools.cycle(colors)

    global_x_max = 0

    # 遍历所有数据，依次叠加到画布上
    y_stacked_by_file = {}

    for idx, (filename, df) in enumerate(data_dict.items()):
        # 识别列
        x_col = 'min' if 'min' in df.columns else df.columns[0]
        y_col = 'Intensity' if 'Intensity' in df.columns else df.columns[1]

        # 核心改动：移除写死的 24，尊重真实数据的右边界
        clean_x = pd.to_numeric(df[x_col], errors='coerce')
        if clean_x.notna().any():
            global_x_max = max(global_x_max, clean_x.max())

        # 核心逻辑：计算并应用 Y 轴偏移量 (Waterfall effect)
        # 强制转换为数值类型，防止仪器导出的烂格式带了字符串导致 + 报错而被拦截
        clean_y = pd.to_numeric(df[y_col], errors='coerce').fillna(0)

        # 厘米归一化堆叠：每条曲线的幅值缩放到设定高度，基线按 (高度+偏移) 逐条上移；
        # 原始量纲不再参与绘制，Y 轴整体以厘米为单位
        if stack_mode_cm:
            baseline_cm = idx * slot_cm
            y_min, y_max = float(clean_y.min()), float(clean_y.max())
            span = (y_max - y_min) or 1.0
            y_data = (clean_y - y_min) / span * trace_height_cm + baseline_cm
        else:
            y_data = clean_y + (idx * float(y_offset))

        y_stacked_by_file[filename] = (clean_x, y_data)

        # 自定义颜色优先，其次从调色板取色
        current_color = trace_colors.get(filename) or colors[idx % len(colors)]
        
        # 添加此条曲线到画布 (重新启用 WebGL 硬件加速，解决几十万数据点的渲染卡顿)
        fig.add_trace(go.Scattergl(
            x=clean_x,
            y=y_data,
            mode='lines+markers',
            marker=dict(size=6, opacity=0),  # 透明的散点，用于捕获用户的点击事件
            line=dict(color=current_color, width=line_width),
            name=filename  # 图例显示文件名
        ))

        if sample_label_position in ("left", "right"):
            x_numeric = pd.to_numeric(df[x_col], errors='coerce')
            label_points = pd.DataFrame({"x": x_numeric, "y": y_data}).dropna()

            if x_range is not None:
                x_min, x_max = min(x_range), max(x_range)
                label_points = label_points[(label_points["x"] >= x_min) & (label_points["x"] <= x_max)]

            if not label_points.empty:
                label_point = label_points.sort_values("x").iloc[0 if sample_label_position == "left" else -1]
                fig.add_annotation(
                    x=0 if sample_label_position == "left" else 1,
                    xref="paper",
                    y=label_point["y"],
                    yref="y",
                    text=filename,
                    showarrow=False,
                    font=dict(color=current_color, size=sample_label_font_size),
                    bgcolor="rgba(255,255,255,0)",
                    xanchor="right" if sample_label_position == "left" else "left",
                    yanchor="middle",
                    xshift=-12 if sample_label_position == "left" else 12
                )

    # === 遍历并绘制框选的染色区域：只填充曲线到各自基线之间 ===
    # 目标为 "All" 时，每条曲线都在自己的基线之上填充；指定文件时只填那条曲线
    for idx, (filename, df) in enumerate(data_dict.items()):
        x_col = 'min' if 'min' in df.columns else df.columns[0]

        if filename not in y_stacked_by_file:
            clean_x = pd.to_numeric(df[x_col], errors='coerce')
            y_col = 'Intensity' if 'Intensity' in df.columns else df.columns[1]
            clean_y = pd.to_numeric(df[y_col], errors='coerce').fillna(0)
            y_stacked = clean_y + (idx * float(y_offset))
        else:
            clean_x, y_stacked = y_stacked_by_file[filename]

        baseline_cm = (idx * slot_cm) if stack_mode_cm else 0.0

        for region in colored_regions:
            target_file = "All" if isinstance(region, tuple) else region.get("target_file", "All")
            if target_file not in ("All", filename):
                continue

            x_min = region[0] if isinstance(region, tuple) else region["xmin"]
            x_max = region[1] if isinstance(region, tuple) else region["xmax"]
            region_color = None if isinstance(region, tuple) else region.get("color")

            mask = (pd.to_numeric(clean_x, errors='coerce') >= x_min) & (
                pd.to_numeric(clean_x, errors='coerce') <= x_max
            )
            x_filled = clean_x[mask]
            y_filled = y_stacked[mask]

            if len(x_filled) == 0:
                continue

            # 构建闭合的多边形：沿着曲线走，然后垂直落回基线，闭合
            x_poly = x_filled.tolist() + [x_filled.iloc[-1], x_filled.iloc[0], x_filled.iloc[0]]
            y_poly = y_filled.tolist() + [baseline_cm, baseline_cm, y_filled.iloc[0]]

            fig.add_trace(go.Scatter(
                x=x_poly,
                y=y_poly,
                fill='toself',
                fillcolor=(f"{region_color}40" if region_color else 'rgba(169, 169, 169, 0.4)'),
                line=dict(color='rgba(255,255,255,0)'),
                hoverinfo='skip',
                showlegend=False
            ))

    # === 峰标记：灰色虚线从横轴延伸到峰顶截止，编号悬浮在峰顶上方 ===
    for marker in peak_markers:
        target_x = float(marker["x"])
        top = None
        for filename, (clean_x, y_stacked) in y_stacked_by_file.items():
            if len(clean_x) == 0:
                continue
            distances = (clean_x - target_x).abs()
            nearest_idx = distances.idxmin()
            y_value = float(y_stacked.loc[nearest_idx])
            if top is None or y_value > top:
                top = y_value

        if top is not None:
            fig.add_shape(
                type="line",
                xref="x",
                yref="y",
                x0=target_x,
                x1=target_x,
                y0=-bottom_padding_cm,
                y1=top,
                line=dict(color="rgba(148, 163, 184, 0.7)", width=1, dash="dash"),
            )
            fig.add_annotation(
                xref="x",
                yref="y",
                x=target_x,
                y=top + 0.25,
                yanchor="bottom",
                text=str(marker.get("label", "")),
                showarrow=False,
                font=dict(color="#000000", size=marker_font_size),
            )
        else:
            fig.add_vline(
                x=target_x,
                line_width=1,
                line_dash="dash",
                line_color="rgba(148, 163, 184, 0.7)",
            )
            fig.add_annotation(
                xref="x",
                yref="paper",
                x=target_x,
                y=1.02,
                text=str(marker.get("label", "")),
                showarrow=False,
                font=dict(color="#000000", size=marker_font_size),
            )

    # 3. 优化图表样式，保持极简白底风格，符合顶刊要求
    margin_left = estimate_sample_label_margin(
        data_dict,
        sample_label_position,
        sample_label_font_size
    ) if sample_label_position == "left" else 20
    margin_right = estimate_sample_label_margin(
        data_dict,
        sample_label_position,
        sample_label_font_size
    ) if sample_label_position == "right" else 20

    # 堆叠模式：按厘米反推画布高度 = 固定上下边距(30+60)px + 内容厘米数精确换算（96dpi）
    total_stack_cm = len(data_dict) * slot_cm + bottom_padding_cm

    size_update = {}
    if stack_mode_cm:
        size_update["height"] = 90 + math.ceil(total_stack_cm * CM_TO_PX)
    if plot_width_cm is not None:
        # 物理宽度模式：绘图区宽度 + 左右样品名边距
        size_update["width"] = round(plot_width_cm * CM_TO_PX + margin_left + margin_right)

    fig.update_layout(
        template="plotly_white",        # 纯白极简主题
        xaxis_title=x_title,            # X轴多语言提示
        yaxis_title=y_title,            # Y轴多语言提示
        hovermode="x unified",          # 显示统一的悬浮数据框，方便精确看数据点
        margin=dict(
            l=margin_left,
            r=margin_right,
            t=30,
            b=60
        ), # 底部 60px 为 X 轴刻度与标题预留，样品名显示在图外侧时为文字预留左右边距
        dragmode="pan",                 # 默认启用平移模式
        clickmode="event+select",       # 确保点击能被当做 select 事件捕捉
        uirevision=True,                # 核心机制：保持用户的缩放和平移状态，不会因为加了线而重置图表
        showlegend=show_legend,         # 控制图例显示与否
        legend=dict(
            orientation="v", yanchor="top", y=1, xanchor="right", x=0.99,
            traceorder="reversed"       # 修复：图例顺序与堆叠顺序相反的问题
        ), # 把图例放到右上角防遮挡
        **size_update
    )
    
    # 4. 定制坐标轴样式
    final_x_range = x_range if x_range is not None else [0, global_x_max]
    
    fig.update_xaxes(
        range=final_x_range,
        showline=True,                     # 显示底部的实线
        linewidth=axis_line_width,         # 轴线厚度可调
        linecolor='black',                 # 实线黑色
        ticks="outside",                   # 主刻度向外突出
        tickwidth=axis_line_width,         # 主刻度厚度跟随轴线
        tickcolor='black',                 # 主刻度黑色
        ticklen=6,                         # 主刻度长度
        tickfont=dict(size=tick_font_size),          # 刻度文字字号可调
        title=dict(font=dict(size=tick_font_size)),  # 轴标题字号跟随刻度字号
        minor=dict(
            ticks="outside",               # 副刻度也是向外
            tickcolor='black',
            tickwidth=axis_line_width,
            ticklen=3                      # 副刻度长度更短，不显示文字
        )
    )

    fig.update_yaxes(
        showgrid=False,           # 去除默认的水平灰色网格线
        zeroline=False,           # 去除 Y=0 这条特殊基准线，保持纯净
        visible=show_y_axis,      # 控制 Y 轴整体是否可见
        showticklabels=show_y_axis, # 控制 Y 轴刻度文字是否可见
    )

    # 堆叠模式下 Y 轴固定为厘米坐标，禁用自动留白，保证每条曲线高度精确
    if stack_mode_cm:
        fig.update_yaxes(range=[-bottom_padding_cm, len(data_dict) * slot_cm], autorange=False)

    return fig
