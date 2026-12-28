"""BarTender 标签 1:1 生成（87.5×60mm）：色漆编号库、配比/净重/生产日期/检验员、PNG/PDF/BarTender 数据源与受控打印。"""

from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from PIL import Image, ImageDraw, ImageFont

from . import store

DPI = 300
W_PX = 1033  # 87.5mm @ 300dpi = 1033.46
H_PX = 709   # 60mm @ 300dpi = 708.66
W_MM = 87.5
H_MM = 60.0

_FONT_CANDIDATES = [
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _font_path() -> str | None:
    for p in _FONT_CANDIDATES:
        if Path(p).is_file():
            return p
    return None


def _font(size: int, bold: bool = False):
    fp = _font_path()
    if fp:
        return ImageFont.truetype(fp, size)
    return ImageFont.load_default(size=size)


def _fit_font(draw: ImageDraw.ImageDraw, text: str, max_w: int, start_size: int, min_size: int = 20):
    sz = start_size
    f = _font(sz)
    while sz > min_size and draw.textlength(text, font=f) > max_w:
        sz -= 2
        f = _font(sz)
    return f, sz


def _draw_center(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, size: int, fill=(0, 0, 0), bold=False, min_size=18):
    x0, y0, x1, y1 = box
    f, sz = _fit_font(draw, text, (x1 - x0) - 14, size, min_size)
    sw = 1 if bold else 0
    bbox = draw.textbbox((0, 0), text, font=f, stroke_width=sw)
    tw = draw.textlength(text, font=f) + 2 * sw
    th = bbox[3] - bbox[1]
    tx = x0 + ((x1 - x0) - tw) / 2
    ty = y0 + ((y1 - y0) - th) / 2 - bbox[1]
    draw.text((tx, ty), text, font=f, fill=fill, stroke_width=sw, stroke_fill=fill)


def _draw_left(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, size: int, fill=(0, 0, 0), bold=False, pad=14):
    x0, y0, x1, y1 = box
    f, sz = _fit_font(draw, text, (x1 - x0) - pad - 8, size)
    sw = 1 if bold else 0
    bbox = draw.textbbox((0, 0), text, font=f, stroke_width=sw)
    th = bbox[3] - bbox[1]
    ty = y0 + ((y1 - y0) - th) / 2 - bbox[1]
    draw.text((x0 + pad, ty), text, font=f, fill=fill, stroke_width=sw, stroke_fill=fill)


def _draw_ccc(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int]) -> None:
    """Draw a clean vector CCC-style circular emblem in the top-right cell."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    # 3 rotated C ellipses in a diamond/CCC cluster
    # top C, bottom-left C, bottom-right C
    d = int(min(w, h) * 0.62)
    positions = [
        (x0 + (w - d) / 2, y0 + 2),
        (x0 + (w - d) * 0.12, y0 + h - d - 2),
        (x0 + (w - d) * 0.88, y0 + h - d - 2),
    ]
    # official CCC-like: outer three C arcs arranged around center
    cx, cy = x0 + w / 2, y0 + h / 2
    r = min(w, h) * 0.44
    # Draw outer ellipse ring + inner two facing C arcs for crisp official-style mark
    draw.ellipse((x0 + 4, y0 + 2, x1 - 4, y1 - 2), outline=(0, 0, 0), width=4)
    inset_x = (x1 - x0) * 0.18
    inset_y = (y1 - y0) * 0.20
    # left C
    draw.arc((x0 + inset_x, y0 + inset_y, cx + (x1 - x0) * 0.05, y1 - inset_y), start=65, end=295, fill=(0, 0, 0), width=4)
    # right C (mirrored)
    draw.arc((cx - (x1 - x0) * 0.05, y0 + inset_y, x1 - inset_x, y1 - inset_y), start=-115, end=115, fill=(0, 0, 0), width=4)


def paint_label_png(
    spec: dict[str, Any],
    out_png: str | Path,
    *,
    product_code: str = "GS-9",
    material: str = "聚氨酯",
    hardener_code: str = "GS-8",
    thinner_code: str = "GS-88",
    factory_code: str = "L010210",
) -> dict[str, Any]:
    name = str(spec.get("name") or "").strip()
    huohao = str(spec.get("huohao") or spec.get("model") or "").strip()
    huohao_clean = huohao.replace(":", "").replace("：", "").replace(" ", "")
    spec_kg = spec.get("net_weight", spec.get("spec"))
    if isinstance(spec_kg, str):
        net_txt = spec_kg if "KG" in spec_kg.upper() else f"{spec_kg}KG"
        spec_num = re.sub(r"[^\d.]", "", spec_kg) or "25"
    else:
        sn = float(spec_kg) if spec_kg is not None else 25.0
        spec_num = f"{sn:g}"
        net_txt = f"{spec_num}KG"

    ratio_str = str(spec.get("ratio") or "").strip()
    if not ratio_str:
        is_gloss = ("亮光" in name) and ("哑光" not in name)
        ratio_str = "1:0.8:0.2" if is_gloss else "1:0.5:0.2"
    parts = [p for p in re.split(r"[:：]", ratio_str) if p.strip()]
    if len(parts) == 2:
        ratio_display = f"{parts[0].strip()}   :   {parts[1].strip()}"
    elif len(parts) >= 3:
        ratio_display = f"{parts[0].strip()}   :   {parts[1].strip()}   :   {parts[2].strip()}"
    else:
        ratio_display = "1   :   0.5   :   0.2"
        parts = ["1", "0.5", "0.2"]

    prod_date = str(spec.get("prod_date") or dt.date.today().isoformat()).strip()
    pm = re.search(r"(20\d{2})\D+(\d{1,2})\D+(\d{1,2})", prod_date)
    if pm:
        prod_date = f"{int(pm.group(1)):04d}-{int(pm.group(2)):02d}-{int(pm.group(3)):02d}"
    inspector = str(spec.get("inspector") or "01").strip().strip("（）()")
    shelf = str(spec.get("shelf_life") or "12个月")

    img = Image.new("RGB", (W_PX, H_PX), (255, 255, 255))
    d = ImageDraw.Draw(img)
    L, T, R, B = 14, 14, W_PX - 14, H_PX - 14
    d.rectangle((L, T, R, B), outline=(0, 0, 0), width=4)
    L, T, R, B = L + 5, T + 5, R - 5, B - 5
    d.rectangle((L, T, R, B), outline=(0, 0, 0), width=1)

    xl = L + 220  # left label column boundary (x1)
    # horizontal dividers
    y1 = T + 80            # end of row1 (产品型号)
    y23 = y1 + 132         # end of row2+3 (执行标准 / 涂层危害性)
    y2_mid = y1 + 62       # left-only divider between 执行标准 & 涂层危害性
    y4 = y23 + 62          # end of row4 (施工方式)
    y5 = y4 + 88           # end of row5 (产品货号 名称)
    y6a = y5 + 52          # sub-divider between 配比组分 & 配比数字 (right side only)
    y6 = y6a + 58          # end of row6 (配漆比例)
    y7 = y6 + 100          # end of row7 (生产日期)
    # row8 goes to B (=690, check: 19+80=99, +132=231, +62=293, +88=381, +52=433, +58=491, +100=591, remaining B-591=99)
    for yy in (y1, y23, y4, y5, y6, y7):
        d.line((L, yy, R, yy), fill=(0, 0, 0), width=3)
    # partial horizontal lines (left column only for 执行标准/涂层危害性, right side only for 配比 subrows)
    d.line((L, y2_mid, xl, y2_mid), fill=(0, 0, 0), width=2)
    d.line((xl, y6a, R, y6a), fill=(0, 0, 0), width=2)
    # left column vertical line (full height)
    d.line((xl, T, xl, B), fill=(0, 0, 0), width=3)

    # left labels
    _draw_center(d, (L, T, xl, y1), "产品型号", 32)
    _draw_center(d, (L, y1, xl, y2_mid), "执行标准", 30)
    _draw_center(d, (L, y2_mid, xl, y23), "涂层危害性", 28)
    _draw_center(d, (L, y23, xl, y4), "施工方式", 32)
    _draw_center(d, (L, y4, xl, y5), "产品货号 名称", 25)
    # 配漆比例 left label spans two subrows (centered stack)
    _draw_center(d, (L, y5 + 2, xl, y6a), "配漆比例", 28)
    _draw_center(d, (L, y6a - 4, xl, y6 - 4), "（质量比）", 25)
    _draw_center(d, (L, y6, xl, y7), "生产日期", 32)
    _draw_center(d, (L, y7, xl, B), "产品净重", 32)

    # Row 1 right: GS-9 成膜物质 聚氨酯 + CCC
    f_p, _ = _fit_font(d, product_code, 120, 38)
    d.text((xl + 28, T + 20), product_code, font=f_p, fill=(0, 0, 0), stroke_width=1, stroke_fill=(0, 0, 0))
    d.text((xl + 150, T + 24), "成膜物质", font=_font(32), fill=(0, 0, 0))
    d.text((xl + 330, T + 24), material, font=_font(32), fill=(0, 0, 0))
    _draw_ccc(d, (R - 118, T + 6, R - 12, y1 - 6))

    # Row 2+3 right merged (3 lines, NO horizontal lines inside right area)
    std1 = f"GB 30981.2-2025    工厂代码：{factory_code}"
    std2 = "GB /T23997-2009 适用于室内装饰装修"
    std3 = "GB 30981.2-S-Pb ≤ 90-C"
    f_s1, _ = _fit_font(d, std1, R - xl - 30, 33)
    f_s2, _ = _fit_font(d, std2, R - xl - 30, 33)
    f_s3, _ = _fit_font(d, std3, R - xl - 30, 33)
    d.text((xl + 16, y1 + 6), std1, font=f_s1, fill=(0, 0, 0))
    d.text((xl + 16, y1 + 46), std2, font=f_s2, fill=(0, 0, 0))
    d.text((xl + 16, y1 + 88), std3, font=f_s3, fill=(0, 0, 0))

    # Row 4 施工方式 (regular weight like original template)
    _draw_center(d, (xl, y23, R, y4), "工厂化涂装或现场涂装", 40, bold=False)

    # Row 5 货号 + 品名
    title_txt = f"{huohao_clean}  {name}".strip()
    _draw_center(d, (xl, y4, R, y5), title_txt, 46, bold=True)

    # Row 6 配比
    comps = [f"{product_code}主剂", f"{hardener_code}固化剂", f"{thinner_code}稀释剂"]
    span = R - xl
    centers = [xl + int(span * 0.18), xl + int(span * 0.50), xl + int(span * 0.82)]
    for ctext, cx in zip(comps, centers):
        f_c, _ = _fit_font(d, ctext, int(span * 0.32), 31)
        tw = d.textlength(ctext, font=f_c)
        bb = d.textbbox((0, 0), ctext, font=f_c)
        th = bb[3] - bb[1]
        d.text((cx - tw / 2, y5 + (y6a - y5 - th) / 2 - bb[1]), ctext, font=f_c, fill=(0, 0, 0))
    # teal ratio numbers
    _draw_center(d, (xl, y6a, R, y6), ratio_display, 46, fill=(60, 198, 206), bold=True)

    # Row 7 & Row 8 three columns
    xa = xl + int((R - xl) * 0.44)
    xb = xl + int((R - xl) * 0.73)
    for vx in (xa, xb):
        d.line((vx, y6, vx, B), fill=(0, 0, 0), width=3)
    _draw_center(d, (xl, y6, xa, y7), prod_date, 34, bold=True)
    _draw_center(d, (xa, y6, xb, y7), "保质期", 34)
    _draw_center(d, (xb, y6, R, y7), shelf, 32)
    _draw_center(d, (xl, y7, xa, B), net_txt, 46, bold=True)
    _draw_center(d, (xa, y7, xb, B), f"检验员（{inspector}）", 30)
    _draw_center(d, (xb, y7, R, B), "合格", 44, bold=True)

    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_png, format="PNG", dpi=(DPI, DPI))
    return {
        "png": str(out_png), "width_px": W_PX, "height_px": H_PX, "dpi": DPI,
        "ratio": ratio_str, "ratio_display": ratio_display, "net": net_txt, "prod_date": prod_date,
        "huohao": huohao_clean, "name": name, "inspector": inspector,
        "comps": comps, "product_code": product_code, "material": material, "factory_code": factory_code,
        "shelf": shelf, "std": [std1, std2, std3],
    }


def pngs_to_pdfs(pngs: list[str], work_dir: Path, base_stem: str) -> tuple[list[str], str]:
    """Single-page PDF per label + combined multi-page PDF at exact 87.5x60mm page size."""
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as rl_canvas

    out_dir = work_dir / "pdf"
    out_dir.mkdir(parents=True, exist_ok=True)
    singles = []
    for i, p in enumerate(pngs, 1):
        sp = out_dir / f"{Path(p).stem}.pdf"
        c = rl_canvas.Canvas(str(sp), pagesize=(W_MM * mm, H_MM * mm))
        c.drawImage(p, 0, 0, width=W_MM * mm, height=H_MM * mm)
        c.showPage()
        c.save()
        singles.append(str(sp))
    combined = out_dir / f"{base_stem}_标签合集.pdf"
    cc = rl_canvas.Canvas(str(combined), pagesize=(W_MM * mm, H_MM * mm))
    for p in pngs:
        cc.drawImage(p, 0, 0, width=W_MM * mm, height=H_MM * mm)
        cc.showPage()
    cc.save()
    return singles, str(combined)


def build_bartender_files(label_dicts: list[dict[str, Any]], color_map_info: dict[str, str], out_dir: Path, stem: str, source_btw: str = "") -> tuple[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    xlsx_path = out_dir / f"{stem}_BarTender数据源.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "标签数据"
    headers = [
        "序号", "色漆编号(货号)", "产品型号", "成膜物质", "产品货号名称", "品名",
        "主剂组分", "固化剂组分", "稀释剂组分", "配比主剂", "配比固化剂", "配比稀释剂",
        "配漆比例文本", "生产日期", "保质期", "净重KG", "检验员", "检验结论",
        "执行标准1", "执行标准2", "执行标准3", "工厂代码", "施工方式", "CCC标志", "样品表颜色对照",
    ]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F4E78")
        c.alignment = Alignment(horizontal="center", vertical="center")
    for i, ld in enumerate(label_dicts, 1):
        rparts = re.split(r"\s*:\s*", ld["ratio"])
        while len(rparts) < 3:
            rparts.append("0.2")
        key = ld["name"]
        ref = color_map_info.get(key, "") or color_map_info.get(ld["huohao"], "")
        ws.append([
            i, ld["huohao"], ld["product_code"], ld["material"], f"{ld['huohao']} {ld['name']}", ld["name"],
            ld["comps"][0], ld["comps"][1], ld["comps"][2],
            rparts[0], rparts[1], rparts[2],
            ld["ratio"], ld["prod_date"], ld["shelf"], float(re.sub(r"[^\d.]", "", ld["net"]) or 25),
            ld["inspector"], "合格",
            ld["std"][0].split("工厂代码")[0].strip(), ld["std"][1], ld["std"][2], ld["factory_code"],
            "工厂化涂装或现场涂装", "是", ref,
        ])
    for idx, w in enumerate([6, 18, 10, 10, 32, 22, 12, 12, 14, 10, 10, 10, 14, 14, 10, 10, 10, 10, 22, 30, 24, 12, 24, 8, 24], 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws2 = wb.create_sheet("字段说明")
    ws2.append(["说明", "内容"])
    ws2.append(["标签尺寸", f"{W_MM}mm × {H_MM}mm（1:1），300 DPI PNG"])
    ws2.append(["BarTender 对接", "在 BarTender 中打开现有 .btw 模板，选择“数据库连接设置 → 文件 → Microsoft Excel”，指向本工作簿，字段名与上表表头一一对应；或使用同目录 XML Script 配合命名数据源。"])
    ws2.append(["配比规则", "默认哑光色漆 主剂:固化剂:稀释剂 = 1:0.5:0.2，亮光色漆 = 1:0.8:0.2（均来自现场标签实录，可按指令覆盖）。"])
    wb.save(xlsx_path)
    wb.close()

    xml_path = out_dir / f"{stem}_BarTender.xml"
    btw_name = Path(source_btw).name if source_btw else "哑光色漆.btw"
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<XMLScript Version="9.0">']
    for ld in label_dicts:
        lines.append(f'  <Command Name="PrintLabel_{escape(ld["huohao"])}">')
        lines.append(f'    <Open><FileName>{escape(btw_name)}</FileName></Open>')
        lines.append("    <Print>")
        lines.append(f'      <NamedSubString Name="产品货号"><Value>{escape(ld["huohao"])}</Value></NamedSubString>')
        lines.append(f'      <NamedSubString Name="产品名称"><Value>{escape(ld["name"])}</Value></NamedSubString>')
        lines.append(f'      <NamedSubString Name="配漆比例"><Value>{escape(ld["ratio"])}</Value></NamedSubString>')
        lines.append(f'      <NamedSubString Name="生产日期"><Value>{escape(ld["prod_date"])}</Value></NamedSubString>')
        lines.append(f'      <NamedSubString Name="净重"><Value>{escape(ld["net"])}</Value></NamedSubString>')
        lines.append(f'      <NamedSubString Name="检验员"><Value>{escape(ld["inspector"])}</Value></NamedSubString>')
        lines.append("    </Print>")
        lines.append("  </Command>")
    lines.append("</XMLScript>")
    xml_path.write_text("\n".join(lines), encoding="utf-8")
    return str(xlsx_path), str(xml_path)


def load_color_code_map(user_id: int, source_dir: str) -> dict[str, Any]:
    kv_cache = store.get_kv(user_id, "color_code_map_cache", None)
    src_hxm = None
    for p in (Path(source_dir) / "26年出货单打印" / "侯雪梅.xlsx", Path(source_dir) / "侯雪梅.xlsx"):
        if p.is_file():
            src_hxm = p
            break
    mtime = src_hxm.stat().st_mtime_ns if src_hxm else 0
    if kv_cache and kv_cache.get("mtime") == mtime and kv_cache.get("source_dir") == source_dir:
        pairs = kv_cache["pairs"]
    else:
        pairs = []
        if src_hxm:
            wb = load_workbook(src_hxm, read_only=True, data_only=True)
            if "色漆编号" in wb.sheetnames:
                ws = wb["色漆编号"]
                for row in ws.iter_rows(min_row=3, max_col=5, values_only=True):
                    for c_num, c_name in ((0, 1), (3, 4)):
                        num_v, nm_v = row[c_num], row[c_name]
                        if num_v is not None and nm_v is not None and str(nm_v).strip():
                            code = str(num_v).replace("\n", " ").strip()
                            cname = str(nm_v).strip()
                            pairs.append({"code": code, "name": cname})
            wb.close()
        custom = store.get_kv(user_id, "color_code_map_custom", []) or []
        pairs.extend(custom)
        store.set_kv(user_id, "color_code_map_cache", {"mtime": mtime, "source_dir": source_dir, "pairs": pairs})

    by_name: dict[str, str] = {}
    for p in pairs:
        by_name.setdefault(p["name"], p["code"])
        by_name.setdefault(p["code"], p["name"])
    return {"count": len(pairs), "pairs": pairs, "by_name": by_name}


def query_color_code(user_id: int, source_dir: str, query: str) -> dict[str, Any]:
    cm = load_color_code_map(user_id, source_dir)
    q = query.strip()
    hits = []
    for p in cm["pairs"]:
        if q in p["code"] or q in p["name"]:
            hits.append(p)
    return {"ok": True, "query": q, "count": cm["count"], "hits": hits[:12]}


def _label_meta_of(text: str, net_g: Any = None, ratio_g: str = "", pd_g: str = "", ins_g: str = "") -> tuple[Any, str, str, str]:
    ratio = ratio_g
    mr = re.search(r"(?:配比|比例)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*[:：]\s*(\d+(?:\.\d+)?)(?:\s*[:：]\s*(\d+(?:\.\d+)?))?", text)
    if mr:
        ratio = ":".join(g for g in mr.groups() if g)
    net = net_g
    mn = re.search(r"(?:净重|每桶(?:规格|净重)|规格)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)?", text)
    if mn:
        net = float(mn.group(1))
    pd = pd_g
    mpd = re.search(r"(?:生产日期|日期|产期)\s*[:：]?\s*(\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?|\d{1,2}月\d{1,2}日?)", text)
    if mpd:
        pd = mpd.group(1)
    if pd and not re.match(r"^20\d{2}", pd):
        mmd = re.search(r"(\d{1,2})\D+(\d{1,2})", pd)
        if mmd:
            pd = f"{dt.date.today().year:04d}-{int(mmd.group(1)):02d}-{int(mmd.group(2)):02d}"
    ins = ins_g
    mi = re.search(r"检验员\s*[:：]?\s*[（(]?([A-Za-z0-9]+)[）)]?", text)
    if mi:
        ins = mi.group(1)
    return net, ratio, pd, ins


def _strip_label_meta(text: str) -> str:
    s = text
    s = re.sub(r"(?:配比|比例)\s*[:：]?\s*\d+(?:\.\d+)?\s*[:：]\s*\d+(?:\.\d+)?(?:\s*[:：]\s*\d+(?:\.\d+)?)?", " ", s)
    s = re.sub(r"(?:净重|每桶(?:规格|净重)|规格|生产日期|日期|产期|检验员|保质期)\s*[:：]?\s*(?:\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?|\d{1,2}月\d{1,2}日?|[A-Za-z0-9.（）()]+)", " ", s)
    s = re.sub(r"(?:帮我|麻烦|请|给我|给我做|按|生成|制作|制作一张|打一张|做|来一张|出一张|一张|一份|一个|两张|两张|几张|标签|油漆标签|产品标签|标签内容)", " ", s)
    return s


def parse_labels_from_message(user_id: int, base: str, msg: str, sess: dict[str, Any]) -> list[dict[str, Any]]:
    from .order_parse import _MODEL_RE

    net, ratio, prod_date, inspector = _label_meta_of(msg, None, "", dt.date.today().isoformat(), "01")
    pd_norm = prod_date or dt.date.today().isoformat()
    cm = load_color_code_map(user_id, base)
    by_name = cm.get("by_name") or {}

    # explicit reference to the just-issued order ("按刚才的单做标签" / "第2行做标签" without new model)
    has_explicit_model = bool(_MODEL_RE.search(msg)) or bool(re.search(r"(?:货号|型号)\s*[:：]?", msg))
    ref_last_order = (any(w in msg for w in ("刚才", "这单", "该单", "这批", "刚开", "上面", "那张单", "上一单")) and not has_explicit_model) or (
        "第" in msg and "行" in msg and "标签" in msg and not has_explicit_model
    )
    if ref_last_order:
        conn = store.connect(user_id)
        try:
            row = conn.execute("SELECT items_json, order_no FROM orders ORDER BY created_at DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        only_idx = None
        mrow = re.search(r"第\s*(\d+)\s*行", msg)
        if mrow:
            only_idx = int(mrow.group(1)) - 1
        if row and row["items_json"]:
            import json
            specs = []
            for idx, it in enumerate(json.loads(row["items_json"])):
                if only_idx is not None and idx != only_idx:
                    continue
                specs.append({
                    "model": it.get("model") or "", "huohao": it.get("model") or "",
                    "name": it.get("name") or "", "net_weight": net if net is not None else it.get("spec"),
                    "ratio": ratio, "prod_date": pd_norm,
                    "inspector": inspector, "ref_order_no": row["order_no"],
                })
            if specs:
                return specs
        if only_idx is not None or not re.search(r"[A-Za-z0-9一-龥]+-?[A-Za-z0-9]*\s+[一-龥]", _strip_label_meta(msg)):
            return []

    # explicit single-label field block: 货号/型号 + 品名/名称 without separators
    mh = re.search(r"(?:货号|型号)\s*[:：]?\s*([A-Za-z0-9#*+\-（）()]+(?:[:：][一-龥]{1,5})?)", msg)
    mp2 = re.search(r"(?:品名|名称)\s*[:：]?\s*(PU[^\s，,、;；]+|[^，,、;；\s]{2,}(?:色漆|清漆|固化剂|稀释剂|漆))", msg)
    if mh and mp2 and len(re.findall(r"(?:货号|型号)", msg)) == 1:
        mdl = mh.group(1).strip()
        nm = mp2.group(1).strip()
        if not nm:
            nm = by_name.get(mdl) if isinstance(by_name.get(mdl), str) and any("一" <= ch <= "鿿" for ch in by_name.get(mdl, "")) else "色漆"
        return [{
            "model": mdl, "huohao": mdl, "name": nm, "net_weight": net,
            "ratio": ratio, "prod_date": pd_norm, "inspector": inspector,
        }]

    # strip leading command up to 标签： or 标签：... keep label body
    body = re.sub(r"^.*?(?:标签|色漆标签|产品标签)\s*[:：]\s*", "", msg, count=1) if re.search(r"标签\s*[:：]", msg) else msg
    segments = [s.strip() for s in re.split(r"[，,、;；\n]+", body) if s.strip()]
    specs: list[dict[str, Any]] = []
    for seg in segments:
        if specs and re.match(r"^\s*(?:品名|名称)\s*[:：]?", seg) and not _MODEL_RE.search(seg):
            nm_add = re.sub(r"^\s*(?:品名|名称)\s*[:：]?\s*", "", seg).split("，")[0].strip()
            specs[-1]["name"] = nm_add
            s_net, s_ratio, s_pd, s_ins = _label_meta_of(seg, net, ratio, pd_norm, inspector)
            specs[-1]["net_weight"] = s_net if s_net is not None else specs[-1]["net_weight"]
            specs[-1]["ratio"] = s_ratio
            specs[-1]["inspector"] = s_ins or specs[-1]["inspector"]
            continue
        cleaned = _strip_label_meta(seg).strip(" ：:，,、")
        # remove 货号/型号/名称/品名 labels while preserving model-internal colon (CY-12:主色)
        cleaned = re.sub(r"(?:货号|型号|品名|名称)\s*[:：]\s*", " ", cleaned)
        cleaned = re.sub(r"(?:货号|型号)(?=[A-Za-z0-9])", " ", cleaned)
        cleaned = re.sub(r"(?:品名|名称)(?=[一-龥A-Za-z])", " ", cleaned)
        mm = _MODEL_RE.search(cleaned)
        mdl = ""
        nm = ""
        if mm:
            mdl = mm.group(0).strip()
            cand_rest = (cleaned[:mm.start()] + " " + cleaned[mm.end():]).strip(" ：:，,、")
            nm_m = re.search(r"PU[一-龥A-Za-z0-9]*|[一-龥]{2,}(?:漆|剂|水|油)?", cand_rest)
            nm = nm_m.group(0).strip() if nm_m else cand_rest
        else:
            # no alphanumeric model: try color-code from 色漆编号 map or explicit name
            m_code = re.search(r"\b(\d{3,}(?:-\d+)?)\b", cleaned)
            if m_code:
                mdl = m_code.group(1)
                cand_nm = cleaned.replace(m_code.group(1), "").strip(" ：:，,、")
                if cand_nm and len(cand_nm) >= 2:
                    nm = cand_nm
                elif isinstance(by_name.get(mdl), str):
                    nm = by_name[mdl]
            elif re.search(r"[一-龥]{2,}", cleaned):
                m_name = re.search(r"(PU[^\s，,]+|哑光[^\s，,]+|亮光[^\s，,]+|[一-龥]{2,}(?:色漆|清漆|固化剂|稀释剂))", cleaned)
                if m_name:
                    nm = m_name.group(1)
                    mapped = by_name.get(nm)
                    if isinstance(mapped, str):
                        mdl = mapped
        if not mdl and nm and isinstance(by_name.get(nm), str):
            mdl = by_name[nm]
        if not mdl:
            continue
        if not nm or len(nm) < 2 or nm in ("标签", "色漆标签"):
            mapped_nm = by_name.get(mdl)
            if isinstance(mapped_nm, str) and any("一" <= ch <= "鿿" for ch in mapped_nm):
                nm = mapped_nm
            else:
                tail = cleaned.split(mdl, 1)[-1].strip(" ：:，,、")
                tail = re.sub(r"\d+(?:\.\d+)?\s*(?:KG|kg|公斤)", "", tail).strip()
                nm = tail or "色漆"
        s_net, s_ratio, s_pd, s_ins = _label_meta_of(seg, net, ratio, pd_norm, inspector)
        specs.append({
            "model": mdl, "huohao": mdl, "name": nm,
            "net_weight": s_net if s_net is not None else 25.0,
            "ratio": s_ratio, "prod_date": s_pd or pd_norm, "inspector": s_ins or "01",
        })
    return specs


def _strip_label_meta(msg: str) -> str:
    s = msg
    s = re.sub(r"(?:配比|比例)\s*[:：]?\s*\d+(?:\.\d+)?\s*[:：]\s*\d+(?:\.\d+)?(?:\s*[:：]\s*\d+(?:\.\d+)?)?", " ", s)
    s = re.sub(r"(?:净重|生产日期|检验员|保质期)\s*[:：]?\s*[^\s，,、]+", " ", s)
    s = re.sub(r"帮我|请|给我|做(?:一张|一份|一个|几个|几张|一下)?|生成|制作|打(?:印|出)?|标签|油漆标签|产品标签|要|的", " ", s)
    return s


def list_printers() -> dict[str, Any]:
    lp_path = shutil.which("lp")
    lpstat_path = shutil.which("lpstat")
    printers: list[str] = []
    default_p = None
    raw = ""
    if lpstat_path:
        try:
            ra = subprocess.run([lpstat_path, "-a"], capture_output=True, text=True, timeout=8)
            raw = (ra.stdout or "") + (ra.stderr or "")
            for line in (ra.stdout or "").splitlines():
                m = re.match(r"^\s*([A-Za-z0-9_.@-]+)", line)
                if m and m.group(1).lower() not in ("printer",):
                    printers.append(m.group(1))
            if not printers:
                r = subprocess.run([lpstat_path, "-p"], capture_output=True, text=True, timeout=8)
                for line in (r.stdout or "").splitlines():
                    m = re.match(r"^\s*(?:printer\s+|打印机\s*)([^\s:]+)", line)
                    if m:
                        printers.append(m.group(1))
            rd = subprocess.run([lpstat_path, "-d"], capture_output=True, text=True, timeout=5)
            for m_line in (rd.stdout or "").splitlines():
                if ":" in m_line or "：" in m_line:
                    val = re.split(r"[:：]", m_line, 1)[1].strip()
                    if val and val in printers:
                        default_p = val
        except Exception as e:
            raw = str(e)
    return {"lp_available": bool(lp_path), "lp_path": lp_path, "printers": printers, "default": default_p, "lpstat_raw": raw.strip()[:300]}


def print_labels(lp_files: list[str], printer: str | None = None) -> dict[str, Any]:
    info = list_printers()
    if not info["lp_available"]:
        return {"printed": False, "reason": "本机未安装 CUPS 命令 lp，无法发送打印任务（已生成标签文件）。", "printer_info": info}
    if not info["printers"]:
        return {"printed": False, "reason": f"本机 lpstat 未检测到任何已连接/已配置打印机，未发送打印任务（已生成标签文件）。{info['lpstat_raw']}", "printer_info": info}
    target = printer or info["default"] or info["printers"][0]
    if target not in info["printers"]:
        return {"printed": False, "reason": f"指定打印机「{target}」不在已配置打印机列表 {info['printers']} 中，未发送。", "printer_info": info}
    results = []
    for f in lp_files:
        cp = subprocess.run(["lp", "-d", target, f], capture_output=True, text=True, timeout=30)
        results.append({"file": f, "returncode": cp.returncode, "stdout": cp.stdout.strip(), "stderr": cp.stderr.strip()})
    ok_all = all(r["returncode"] == 0 for r in results)
    return {"printed": ok_all, "printer": target, "jobs": results, "printer_info": info}


def generate_labels(
    user_id: int,
    base: str,
    specs: list[dict[str, Any]],
    *,
    confirmed_print: bool = False,
    printer_name: str | None = None,
) -> dict[str, Any]:
    if not specs:
        return {"ok": False, "error": "未解析到标签品名/货号，请给出型号和品名（如「做一张 JW09-3（非凡） PU哑光米白色漆 配比1:0.5:0.2 净重25KG 的标签」）或开单后说「按刚才的单做标签」。"}
    cm = load_color_code_map(user_id, base)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
    work_dir = store.data_root(user_id) / "labels" / ts
    png_dir = work_dir / "png"
    pngs = []
    label_dicts = []
    for i, sp in enumerate(specs, 1):
        # label 货号展示规则：含括号备注的按用户型号保留或去冒号；与视频一致（260-2（门色）→260-2 若用户型号带括号色位可保留货号原样）
        sp_in = dict(sp)
        p_png = png_dir / f"{i:02d}_{re.sub(r'[^0-9A-Za-z一-龥_-]', '', str(sp_in.get('model') or i))}_{(sp_in.get('name') or '')[:10]}.png"
        ld = paint_label_png(sp_in, p_png)
        pngs.append(ld["png"])
        label_dicts.append(ld)

    singles, combined_pdf = pngs_to_pdfs(pngs, work_dir, f"标签_{ts}")
    xlsx_f, xml_f = build_bartender_files(label_dicts, cm["by_name"], work_dir, f"标签_{ts}")

    # print only on explicit confirmation
    print_res = None
    if confirmed_print:
        # print the combined exact-size PDF once (contains all labels in order)
        print_res = print_labels([combined_pdf], printer=printer_name)
    else:
        info = list_printers()
        print_res = {"printed": False, "reason": "未执行打印（默认只生成标签文件；如需真实打印请回复「确认打印标签」，系统才会调用 lp 发送打印任务）。", "printer_info": info}

    files_out = list(pngs) + [combined_pdf, xlsx_f, xml_f]
    return {
        "ok": True, "labels": label_dicts, "pngs": pngs, "pdfs": singles, "combined_pdf": combined_pdf,
        "xlsx": xlsx_f, "xml": xml_f, "files": files_out, "print": print_res,
        "color_map_count": cm["count"], "work_dir": str(work_dir),
    }


def handle_chat(user_id: int, base: str, msg: str, sess: dict[str, Any]) -> dict[str, Any] | None:
    compact = msg.replace(" ", "")
    # confirm print of last generated labels
    if compact in ("确认打印标签", "确认打印", "打印刚才的标签"):
        last_lbl = store.get_kv(user_id, "last_label_batch", None)
        if not last_lbl or not last_lbl.get("combined_pdf"):
            return {"reply": "还没有已生成的标签批次可打印。请先让我做标签，核对标签图后再回复「确认打印标签」。", "intent": "label_print_none"}
        mp = re.search(r"(?:用|到)\s*([A-Za-z0-9_\-]+)\s*打印机", msg)
        pr = print_labels([last_lbl["combined_pdf"]], printer=mp.group(1) if mp else None)
        info = pr.get("printer_info") or {}
        if pr.get("printed"):
            jobs_txt = "；".join(f"{j['file'].split('/')[-1]} → {j['stdout']}" for j in pr["jobs"])
            return {"reply": f"已向打印机 **{pr['printer']}** 发送标签打印任务（页面尺寸 87.5×60mm），系统返回：{jobs_txt}。\n提示：请现场确认出纸尺寸与碳带/纸张规格匹配。", "intent": "label_printed"}
        return {
            "reply": f"未执行/未完成出纸，如实报告原因：{pr.get('reason') or pr.get('jobs')}\n当前检测到打印机：{info.get('printers') or '无'}，默认打印机：{info.get('default') or '无'}。\n标签 PDF/PNG 已生成，不会谎报已出纸。",
            "intent": "label_print_not_sent",
        }

    # send label png to WeChat target
    m_send = re.search(r"(?:把标签|把刚才的标签|标签图|把标签图).*(?:发给|发给微信|发微信给|微信发给)\s*([^\s，,。]+)", msg) or re.search(r"发标签给\s*([^\s，,。]+)", msg)
    if m_send:
        target = m_send.group(1)
        last_lbl = store.get_kv(user_id, "last_label_batch", None)
        if not last_lbl or not last_lbl.get("pngs"):
            return {"reply": "还没有最近生成的标签图片可发送，请先让我生成标签。", "intent": "label_send_none"}
        from . import outbox_svc
        pngs = last_lbl["pngs"]
        if outbox_svc.is_send_blocked(user_id):
            desks = []
            for p in pngs:
                try:
                    desks.append(str(store.copy_to_desktop(p)))
                except OSError:
                    pass
            for key in ("combined_pdf", "xlsx", "xml"):
                if last_lbl.get(key) and Path(last_lbl[key]).is_file():
                    try:
                        desks.append(str(store.copy_to_desktop(last_lbl[key])))
                    except OSError:
                        pass
            return {
                "reply": f"微信发送功能已暂时封锁，未发往「{target}」。已把 {len(pngs)} 张标签图及配套文件复制到桌面：\n" + "\n".join(desks),
                "intent": "label_wechat_send_blocked",
                "files": desks,
            }
        qids = []
        for p in pngs:
            q = outbox_svc.enqueue(user_id, target, f"标签：{Path(p).stem}", [p])
            qids.append(str(q.get("id")))
        return {
            "reply": f"已把 **{len(pngs)} 张标签图** 放入发往「{target}」的微信发送队列（队列编号：{', '.join('#' + str(q) for q in qids)}），发送进程会自动投递并回写回执。\n图片路径示例：{pngs[0]}",
            "intent": "label_wechat_send",
            "files": pngs,
        }

    # color code lookup
    if "色漆编号" in compact and any(w in compact for w in ("查", "多少", "对应", "是什么", "哪个")) or ("色漆编号" in compact and bool(re.search(r"\d", compact))):
        q = re.sub(r"(色漆编号查询|色漆编号|查一下|查询|查|是什么|什么颜色|颜色|对应|多少|哪个|什么|的|[：:？?，,])", "", compact).strip()
        if not q:
            q = "漆"
        r = query_color_code(user_id, base, q)
        if not r["hits"]:
            return {"reply": f"色漆编号对照表（金汉武色漆样品表共 {r['count']} 条映射）里没查到「{q}」，不编造编号。你可以把对照 Excel 发给我补充进色漆编号库。", "intent": "color_code_miss"}
        lines = [f"色漆编号库（金汉武色漆样品表，共 {r['count']} 条映射）查到与「{q}」相关的记录："]
        for h in r["hits"]:
            lines.append(f"· 编号 `{h['code']}` ↔ 名称 {h['name']}")
        return {"reply": "\n".join(lines), "intent": "color_code_query"}

    # generate labels
    specs = parse_labels_from_message(user_id, base, msg, sess)
    if not specs:
        return {
            "reply": "可以做标签，但我还没读到标签上的货号和品名。你可以：\n"
            "1）直接给：「做一张标签：JW09-3（非凡） PU哑光米白色漆，配比1:0.5:0.2，净重25KG」；\n"
            "2）开单后说：「按刚才的单做标签」（自动按每行型号、品名、每桶规格KG、哑光1:0.5:0.2/亮光1:0.8:0.2配比生成全部标签）。\n"
            "默认版式与现场 87.5×60mm 标签一致（产品型号 GS-9、执行标准、施工方式、配漆比例、生产日期、保质期12个月、净重、检验员01/合格、CCC标）。",
            "intent": "label_need_spec",
        }
    r = generate_labels(user_id, base, specs, confirmed_print=False)
    if not r.get("ok"):
        return {"reply": f"标签生成失败：{r.get('error')}", "intent": "label_fail"}
    store.set_kv(user_id, "last_label_batch", {"combined_pdf": r["combined_pdf"], "pngs": r["pngs"], "xlsx": r["xlsx"], "xml": r["xml"], "created_at": store.now()})

    lines = [f"已按现场 1:1 版式（87.5×60mm，300 DPI，{r['labels'][0]['width_px']}×{r['labels'][0]['height_px']} 像素）生成 **{len(r['labels'])} 张标签**（未打印，避免误出纸）："]
    for i, ld in enumerate(r["labels"], 1):
        ref_line = ""
        # color code library cross-reference (exact or fuzzy)
        cm_info = load_color_code_map(user_id, base)
        ref_code = cm_info["by_name"].get(ld["name"])
        if isinstance(ref_code, str) and re.search(r"\d", ref_code):
            ref_line = f"；色漆编号库对照：{ref_code}↔{ld['name']}"
        lines.append(
            f"标签{i}：产品货号 {ld['huohao']} ｜ {ld['name']} ｜ 配漆比例 {ld['ratio']}（{ld['comps'][0]}/{ld['comps'][1]}/{ld['comps'][2]}）｜ "
            f"生产日期 {ld['prod_date']} ｜ 净重 {ld['net']} ｜ 检验员（{ld['inspector']}）合格{ref_line}"
        )
    lines.append(
        f"\n文件清单（均在 Mod 数据目录下）：\n"
        f"· 标签 PNG 图（{len(r['pngs'])} 张）：{r['pngs'][0]}" + (" 等" if len(r["pngs"]) > 1 else "") + "\n"
        f"· 87.5×60mm 精确尺寸 PDF（可一次打全部标签）：{r['combined_pdf']}\n"
        f"· BarTender Excel 数据源：{r['xlsx']}\n"
        f"· BarTender XML Script（命名数据源映射模板）：{r['xml']}\n"
        f"\n打印与微信说明：回复「把标签发给 文件传输助手」可将标签 PNG 发到微信；回复「确认打印标签」才会调用系统打印。\n"
        f"当前系统打印检测结果：{r['print']['printer_info'].get('printers') or '未检测到打印机'}。提示：BarTender 闭源 .btw 二进制本身不改，BarTender 现场模板可用上面 Excel 数据源一键关联字段。"
    )
    return {"reply": "\n".join(lines), "intent": "label_generate", "files": r["pngs"][:3] + [r["combined_pdf"], r["xlsx"]]}
