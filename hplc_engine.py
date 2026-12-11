import pandas as pd
import plotly.graph_objects as go
import csv
import itertools
import io
import math
from pathlib import Path
import unicodedata

# --- 预设的顶刊/高级配色方案 ---
PALETTES = {
    "Pure Black (Single Color)": ["#000000"],
    "Nature (Colorblind Safe)": ["#0072B2", "#D55E00", "#009E73", "#F0E442", "#56B4E9", "#E69F00", "#CC79A7"],
    "Grayscale Cascade": ["#111111", "#444444", "#777777", "#AAAAAA", "#DDDDDD"],
    "Vibrant (For Screen)": ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2"]
}


def _legacy_cjk_penalty(text: str, core_encoding: str) -> int:
    """Count characters that suggest a legacy CJK decode produced mojibake."""
    penalty = 0
    for char in text:
        if ord(char) < 0x80:
            continue
        code = ord(char)
        if 0xE000 <= code <= 0xF8FF or 0xFF61 <= code <= 0xFF9F:
            penalty += 2
            continue
        try:
            char.encode(core_encoding)
        except UnicodeEncodeError:
            penalty += 1
    return penalty


def decode_text(raw: bytes) -> tuple[str, str]:
    """Decode exported instrument text and return ``(text, encoding)``.

    Python's ``utf-16`` codec accepts almost any even-length byte string when
    no BOM is present, so UTF-16 is only used when a BOM or NUL-byte pattern
    shows the file really is UTF-16. Legacy Windows exports may be GBK/GB18030
    (Chinese) or CP932/Shift-JIS (Japanese); both decodes are tried and the one
    that yields common characters wins, so names such as "△样品" or "サンプル▲"
    survive either way.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace"), "utf-16"

    sample = raw[:4096]
    if len(sample) >= 4:
        even_nuls = sample[0::2].count(0)
        odd_nuls = sample[1::2].count(0)
        half = len(sample) // 2
        if odd_nuls > half * 0.3 and even_nuls == 0:
            return raw.decode("utf-16-le", errors="replace"), "utf-16-le"
        if even_nuls > half * 0.3 and odd_nuls == 0:
            return raw.decode("utf-16-be", errors="replace"), "utf-16-be"

    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    candidates = []
    for order, (encoding, core_encoding) in enumerate((("gb18030", "gb2312"), ("cp932", "shift_jis"))):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        candidates.append((_legacy_cjk_penalty(text, core_encoding), order, text, encoding))
    if candidates:
        _, _, text, encoding = min(candidates)
        return text, encoding
    return raw.decode("utf-8", errors="replace"), "utf-8"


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
        text, detected_encoding = decode_text(raw)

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
    sample_label_font_size: int = 18
) -> go.Figure:
    """
    核心图表引擎：支持多文件、自动配色和瀑布流堆叠(Y-offset)。
    
    参数:
        data_dict: 字典格式，{ '文件名': DataFrame } 
        palette_name: 预设配色方案名称
        line_width: 线的粗细
        y_offset: 每增加一条线，Y轴自动向上平移的量 (mAu)
        
    返回:
        fig: 渲染好的 plotly 图表对象。
    """
    fig = go.Figure()
    colored_regions = colored_regions or []
    
    # 获取选中的配色板，并使用 cycle 以防文件数超分配色数
    colors = PALETTES.get(palette_name, PALETTES["Vibrant (For Screen)"])
    color_cycle = itertools.cycle(colors)

    global_x_max = 0

    # 遍历所有数据，依次叠加到画布上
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
        y_data = clean_y + (idx * float(y_offset))
        
        # 从调色板取色
        current_color = colors[idx % len(colors)]
        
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

    # === 新增：遍历并绘制框选的染色区域 ===
    # 1. 优先绘制“应用到所有”的全局垂直色带 (场景A: 对比有无)
    for region in colored_regions:
        target_file = "All" if isinstance(region, tuple) else region.get("target_file", "All")
        if target_file == "All":
            x_min = region[0] if isinstance(region, tuple) else region["xmin"]
            x_max = region[1] if isinstance(region, tuple) else region["xmax"]
            fig.add_vrect(
                x0=x_min, x1=x_max,
                fillcolor="rgba(169, 169, 169, 0.2)", # 更淡的灰色，防止遮挡
                layer="below",
                line_width=0,
            )
            
    # 2. 接着绘制应用到“特定单根曲线”的面积积分染色 (场景B: 强调目标产物)
    for idx, (filename, df) in enumerate(data_dict.items()):
        x_col = 'min' if 'min' in df.columns else df.columns[0]
        y_col = 'Intensity' if 'Intensity' in df.columns else df.columns[1]
        
        for region in colored_regions:
            # 兼容老版本元组结构
            if isinstance(region, tuple):
                continue # All 已经在上面画过了
            
            x_min = region["xmin"]
            x_max = region["xmax"]
            target_file = region["target_file"]
                
            # 只处理指定给当前曲线的染色
            if target_file != filename:
                continue

            mask = (df[x_col] >= x_min) & (df[x_col] <= x_max)
            df_slice = df[mask]
            if not df_slice.empty:
                x_filled = df_slice[x_col].tolist()
                y_filled = (pd.to_numeric(df_slice[y_col], errors='coerce').fillna(0) + (idx * float(y_offset))).tolist()
                
                # 构建闭合的多边形：沿着曲线走，然后垂直落回基线，再沿着基线回起点，闭合
                x_poly = x_filled + [x_filled[-1], x_filled[0], x_filled[0]]
                y_poly = y_filled + [(idx * float(y_offset)), (idx * float(y_offset)), y_filled[0]]
                
                fig.add_trace(go.Scatter(
                    x=x_poly,
                    y=y_poly,
                    fill='toself',
                    fillcolor='rgba(169, 169, 169, 0.4)',  # 稍微深一点的半透明灰色
                    line=dict(color='rgba(255,255,255,0)'), # 透明边框
                    hoverinfo='skip',
                    showlegend=False
                ))

    # 3. 优化图表样式，保持极简白底风格，符合顶刊要求
    sample_label_margin = estimate_sample_label_margin(
        data_dict,
        sample_label_position,
        sample_label_font_size
    )

    fig.update_layout(
        template="plotly_white",        # 纯白极简主题
        xaxis_title=x_title,            # X轴多语言提示
        yaxis_title=y_title,            # Y轴多语言提示
        hovermode="x unified",          # 显示统一的悬浮数据框，方便精确看数据点
        margin=dict(
            l=sample_label_margin if sample_label_position == "left" else 20,
            r=sample_label_margin if sample_label_position == "right" else 20,
            t=30,
            b=20
        ), # 样品名显示在图外侧时，为文字预留边距
        dragmode="pan",                 # 默认启用平移模式
        clickmode="event+select",       # 确保点击能被当做 select 事件捕捉
        uirevision=True,                # 核心机制：保持用户的缩放和平移状态，不会因为加了线而重置图表
        showlegend=show_legend,         # 控制图例显示与否
        legend=dict(
            orientation="v", yanchor="top", y=1, xanchor="right", x=0.99,
            traceorder="reversed"       # 修复：图例顺序与堆叠顺序相反的问题
        ) # 把图例放到右上角防遮挡
    )
    
    # 4. 定制坐标轴样式
    final_x_range = x_range if x_range is not None else [0, global_x_max]
    
    fig.update_xaxes(
        range=final_x_range,
        showline=True,              # 显示底部的实线
        linewidth=1.5,              # 底部实线厚度
        linecolor='black',          # 实线黑色
        ticks="outside",            # 主刻度向外突出
        tickwidth=1.5,              # 主刻度厚度
        tickcolor='black',          # 主刻度黑色
        ticklen=6,                  # 主刻度长度
        minor=dict(
            ticks="outside",        # 副刻度也是向外
            tickcolor='black',
            tickwidth=1.5,
            ticklen=3               # 副刻度长度更短，不显示文字
        )
    )
    
    fig.update_yaxes(
        showgrid=False,           # 去除默认的水平灰色网格线
        zeroline=False,           # 去除 Y=0 这条特殊基准线，保持纯净
        visible=show_y_axis,      # 控制 Y 轴整体是否可见
        showticklabels=show_y_axis # 控制 Y 轴刻度文字是否可见
    )

    return fig


# --- 保留时间标注 ---
PEAK_MARK_COLOR = "#D62728"
PEAK_LABEL_FONT_SIZE = 12
PEAK_LABEL_BASE_OFFSET = 22   # 标签底部到绘图区顶部的默认距离 (px)
PEAK_LABEL_LEVEL_STEP = 24    # 相邻两层标签之间的垂直间距 (px)


def format_peak_label(x_val: float) -> str:
    return f"{x_val:.3f} min"


def assign_peak_label_levels(
    peaks: list,
    x_range: tuple,
    plot_px_width: float,
    font_size: int = PEAK_LABEL_FONT_SIZE
) -> dict:
    """按保留时间从左到右排布标签，横向会重叠的标签自动放到更高一层。"""
    if not peaks:
        return {}
    x_min, x_max = min(x_range), max(x_range)
    span = max(float(x_max - x_min), 1e-9)
    px_per_unit = max(float(plot_px_width), 1.0) / span

    levels = {}
    level_right_edges = []  # 每一层最右侧标签的右边界 (px)
    for x_val in sorted(peaks):
        half_width = (len(format_peak_label(x_val)) * font_size * 0.6 + 12) / 2
        center = (x_val - x_min) * px_per_unit
        left, right = center - half_width, center + half_width
        for level, edge in enumerate(level_right_edges):
            if left >= edge + 8:
                level_right_edges[level] = right
                levels[x_val] = level
                break
        else:
            level_right_edges.append(right)
            levels[x_val] = len(level_right_edges) - 1
    return levels


def add_peak_markers(
    fig: go.Figure,
    peaks: list,
    x_range: tuple,
    plot_px_width: float,
    font_size: int = PEAK_LABEL_FONT_SIZE,
    label_color: str = PEAK_MARK_COLOR,
    line_color: str = PEAK_MARK_COLOR
) -> go.Figure:
    """绘制保留时间虚线和标签。

    标签通过箭头固定在虚线顶端，在浏览器中拖动标签只会改变标签相对箭头的偏移
    (ax/ay)，虚线位置保持不变。标签按添加顺序排在 annotations 最前面，
    这样新增标记不会打乱已拖动标签的序号，Plotly 才能在重绘后保留拖动结果。
    """
    if not peaks:
        return fig

    levels = assign_peak_label_levels(peaks, x_range, plot_px_width, font_size)
    # 字号变大时同步拉开上下两层标签的间距，避免错层后仍然上下重叠
    level_step = max(PEAK_LABEL_LEVEL_STEP, round(font_size * 1.2) + 10)
    peak_annotations = []
    for x_val in peaks:
        fig.add_vline(
            x=x_val,
            line_width=1.2,
            line_dash="dot",
            line_color=line_color,
            opacity=0.75,
        )
        level = levels.get(x_val, 0)
        peak_annotations.append(go.layout.Annotation(
            x=x_val,
            xref="x",
            y=1,
            yref="paper",
            text=format_peak_label(x_val),
            showarrow=True,
            arrowhead=0,
            arrowwidth=1,
            arrowcolor=line_color,
            standoff=0,
            startstandoff=0,
            ax=0,
            ay=-(PEAK_LABEL_BASE_OFFSET + level * level_step),
            font=dict(color=label_color, size=font_size, family="Arial, Helvetica, sans-serif"),
            bgcolor="rgba(255, 255, 255, 0.95)",
            borderwidth=0,
            borderpad=2,
            opacity=1,
        ))

    fig.layout.annotations = tuple(peak_annotations) + tuple(fig.layout.annotations or ())

    top_levels = max(levels.values()) + 1 if levels else 1
    needed_top = PEAK_LABEL_BASE_OFFSET + (top_levels - 1) * level_step + font_size + 18
    current_top = fig.layout.margin.t if fig.layout.margin.t is not None else 30
    fig.update_layout(margin=dict(t=max(current_top, needed_top)))
    return fig
