"""个人元器件库。仅使用标准库，所有操作都在本地进行。"""
from __future__ import annotations

import argparse
import csv
from datetime import date
from io import StringIO
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
PARTS = "物料ID 类别 品名 品牌 型号或丝印 封装 规格 立创编号 识别 参考资料".split()
PHOTOS = "照片编号 日期 批次ID 物料ID 袋标数 读数 数量依据 备注".split()
EVENTS = "流水ID 日期 动作 批次ID 物料ID 数量 备注".split()
OUT = "物料ID 类别 品名 品牌 型号或丝印 封装 规格 立创编号 识别 已核件数 可用件数 待点批数 库存状态 照片编号 参考资料".split()
COUNTED = {"确认", "手改", "实物"}
PENDING = {"约数", "有货", "混装", "袋标"}
ACTIONS = {"receive": "入库", "count": "实点", "use": "领用", "return": "退回"}
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,60}")
PRIVATE = re.compile(
    r"(?i)(?:\b[a-z]:[\\/]|/Users/|/home/|SO[0-9]{9,}|1[3-9][0-9]{9}|"
    r"gh[pousr]_|github_pat_|[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[a-z]{2,})"
)


def ensure(condition, message):
    if not condition:
        raise ValueError(message)


def number(raw, label, optional=False):
    if optional and raw == "":
        return None
    ensure(re.fullmatch(r"0|[1-9][0-9]{0,8}", raw), f"{label} 要填非负整数")
    return int(raw)


def read_table(path, columns):
    with path.open(encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f, strict=True)
        ensure(rd.fieldnames == columns, f"{path.name} 表头错误")
        return list(rd)


def validate_row(row, cols):
    ensure(list(row) == cols, "发现多余列，含英文逗号的字段需要 CSV 双引号")
    for col, value in row.items():
        ensure(isinstance(value, str) and value == value.strip(), f"检查 {col} 的列数或空格")
        ensure(not re.search(r"[\x00-\x1f]|^[=+@-]", value), f"{col} 含控制字符或公式前缀")
        ensure(not PRIVATE.search(value), f"{col} 疑似包含不宜公开的内容")
        if col.endswith("ID") or col == "照片编号":
            ensure(SAFE_ID.fullmatch(value), f"{col} 无效")
    if "日期" in row:
        ensure(date.fromisoformat(row["日期"]).isoformat() == row["日期"], "日期使用 YYYY-MM-DD")


def as_csv(rows, columns):
    s = StringIO(newline="")
    writer = csv.DictWriter(s, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return s.getvalue().encode("utf-8-sig")


def replace_file(path, data):
    if path.is_file() and path.read_bytes() == data:
        return
    with NamedTemporaryFile("wb", dir=path.parent, prefix=".stock-", delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def compute(parts, photos, events):
    """每批只有一个余额。None 表示待点，0 表示确认为零。"""
    catalog, lots, refs, seen, codes = {}, {}, {}, set(), set()
    for p in parts:
        validate_row(p, PARTS)
        pid, code, url = p["物料ID"], p["立创编号"], p["参考资料"]
        ensure(pid not in catalog, f"{pid} 重复")
        ensure(p["类别"] and p["品名"] and p["规格"], f"{pid} 缺少基本规格")
        ensure(p["识别"] in {"精确", "规格", "待核"}, f"{pid} 识别等级错误")
        if p["识别"] == "精确":
            ensure(p["品牌"] and p["型号或丝印"] and p["封装"], f"{pid} 缺精确型号信息")
        if code:
            ensure(re.fullmatch(r"C[1-9][0-9]+", code) and code not in codes, f"{pid} 立创编号无效或重复")
            codes.add(code)
        if url:
            u = urlsplit(url)
            ensure(u.scheme == "https" and u.hostname and not u.username and not u.password
                   and not u.query, f"{pid} 请使用无凭据、无查询参数的 HTTPS 资料链接")
        catalog[pid] = p.copy()

    for row in photos:
        validate_row(row, PHOTOS)
        photo, pid, lot = row["照片编号"], row["物料ID"], row["批次ID"]
        ensure(photo not in refs and pid in catalog, f"照片 {photo} 重复或物料不存在")
        refs[photo] = row
        kind = row["数量依据"]
        orig = number(row["袋标数"], photo, True)
        qty = number(row["读数"], photo, True)
        if kind == "特写":
            ensure(qty is None and orig is None, f"{photo} 特写不能重复计数")
            continue
        ensure(lot not in lots and len(lot) <= 50, f"{lot} 重复开账或批次ID过长")
        ensure(kind in PENDING | COUNTED, f"{photo} 数量依据错误")
        ensure((kind in COUNTED | {"约数"}) == (qty is not None), f"{photo} 读数与依据冲突")
        ensure(kind != "袋标" or orig is not None, f"{photo} 缺袋标数")
        lots[lot] = {"物料ID": pid, "余额": qty if kind in COUNTED else None,
                     "日期": row["日期"], "依据": kind, "批次ID": lot}
    for row in photos:
        ensure(lots.get(row["批次ID"], {}).get("物料ID") == row["物料ID"],
               f'{row["照片编号"]} 未关联同料的照片主记录')

    on_loan = {}
    for event in events:
        validate_row(event, EVENTS)
        eid, day, action, lot, pid, raw, note = event.values()
        ensure(eid not in seen, f"{eid} 流水重复")
        seen.add(eid)
        ensure(pid in catalog and action in ACTIONS.values(), f"{eid} 物料或动作无效")
        qty = number(raw, eid)
        ensure(action == "实点" or qty > 0, f"{eid} 数量必须大于零")
        if action == "入库":
            ensure(lot not in lots, f"{lot} 已存在，新到货需要新批次")
            lots[lot] = {"物料ID": pid, "余额": qty, "日期": day, "依据": action, "批次ID": lot}
            continue
        ensure(lot in lots and lots[lot]["物料ID"] == pid, f"{lot} 批次或物料不匹配")
        item = lots[lot]
        ensure(day >= item["日期"], f"{lot} 流水日期倒序")
        if action != "实点":
            ensure(item["余额"] is not None, f"{lot} 请先实点")
            deduction = qty if action == "领用" else -qty
            on_loan[lot] = on_loan.get(lot, 0) + deduction
            ensure(on_loan[lot] >= 0, f"{lot} 退回数超过本批已领未退数")
            qty = item["余额"] - deduction
            ensure(qty >= 0, f"{lot} 余额不足")
        ensure(qty < 10**9, f"{lot} 余额超出范围")
        item.update(余额=qty, 日期=day, 依据=action)

    for pid, p in catalog.items():
        batches = [l for l in lots.values() if l["物料ID"] == pid]
        ensure(batches, f"{pid} 缺少照片批次或入库流水")
        pics = [r for r in photos if r["物料ID"] == pid]
        known = sum(l["余额"] or 0 for l in batches)
        pending = sum(l["余额"] is None for l in batches)
        held = p["识别"] == "待核"
        status = "待辨认" if held else ("有可用" if known else ("先实点" if pending else "用完"))
        if known and pending and not held:
            status = "部分待点"
        p.update(已核件数=known, 可用件数=0 if held else known, 待点批数=pending,
                 库存状态=status, 照片编号=" / ".join(r["照片编号"] for r in pics),
                 批次=batches, 核对=pics)
    return list(catalog.values())


def photo_view(stock):
    rows = []
    for p in stock:
        batches = {l["批次ID"]: l for l in p["批次"]}
        for photo in p["核对"]:
            b = batches[photo["批次ID"]]
            status = "仅关联" if photo["数量依据"] == "特写" else (
                "待辨认" if p["识别"] == "待核" else "待实点" if b["余额"] is None else "已核数")
            rows.append({**p, **photo, "当前批次余额": b["余额"] if status != "仅关联" else None,
                         "当前状态": status})
    return sorted(rows, key=lambda r: (r["日期"], r["照片编号"]))


SHEET = "批次ID 物料ID 品名 型号或丝印 封装 规格 照片编号 袋标数 原始依据 参考读数 识别 实点数".split()


def pending(stock):
    rows = []
    for p in stock:
        for b in p["批次"]:
            if b["余额"] is not None:
                continue
            photo = next(x for x in p["核对"] if x["批次ID"] == b["批次ID"]
                         and x["数量依据"] != "特写")
            rows.append({**p, "批次ID": b["批次ID"], "照片编号": photo["照片编号"],
                         "袋标数": photo["袋标数"], "原始依据": photo["数量依据"],
                         "参考读数": photo["读数"], "实点数": ""})
    return sorted(rows, key=lambda row: row["批次ID"])


def add_counts(path, day, stock, events):
    outstanding = {p["批次ID"]: p for p in pending(stock)}
    start = len(events)
    for row in read_table(path, SHEET):
        validate_row(row, SHEET)
        qty = row["实点数"]
        if not qty:
            continue
        lot, pid = row["批次ID"], row["物料ID"]
        ensure(lot in outstanding, f"{lot} 已经实点或不是待点批次")
        source = outstanding.pop(lot)
        ensure(all(row[k] == source[k] for k in SHEET[:-1]), f"{lot} 核对栏变化，请从最新表重填")
        number(qty, lot)
        values = [f"cnt-{lot}", day, "实点", lot, pid, qty, "批量盘点"]
        events.append(dict(zip(EVENTS, values)))
    ensure(len(events) > start, "没有新填的实点数")


def outputs(root, stock):
    data = json.dumps(stock, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = (root / "tools" / "view.html").read_text(encoding="utf-8")
    ensure(template.count("__STOCK__") == 1, "页面模板缺少数据位置")
    detail = "照片编号 批次ID 物料ID 类别 品名 型号或丝印 品牌 封装 规格 立创编号 袋标数 读数 数量依据 当前批次余额 当前状态 备注 日期".split()
    return {"inventory.csv": as_csv(stock, OUT),
            "inspection.csv": as_csv(photo_view(stock), detail),
            "pending.csv": as_csv(pending(stock), SHEET),
            "index.html": template.replace("__STOCK__", data).encode("utf-8")}


def parser():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build", help="生成库存表和离线查询页")
    sub.add_parser("check", help="复算并检查已生成文件")
    sub.add_parser("find", help="按型号、编号或规格查找").add_argument("keywords", nargs="+")
    batch = sub.add_parser("import-counts", help="从待点清单的副本导入已实点数量")
    batch.add_argument("file", type=Path)
    batch.add_argument("--date", default=date.today().isoformat())
    plan = sub.add_parser("need", help="估算单一物料缺口，不扣账")
    plan.add_argument("part")
    plan.add_argument("qty")
    for cmd, name in ACTIONS.items():
        event = sub.add_parser(cmd, help=name)
        event.add_argument("part", help="物料ID")
        event.add_argument("lot", help="批次ID")
        event.add_argument("qty", help="实点填当前总数，其他填本次件数")
        event.add_argument("--id", required=True, help="每笔唯一流水ID，重试沿用同一ID")
        event.add_argument("--date", default=date.today().isoformat())
        event.add_argument("--note", default="")
    return ap


def find(stock, words):
    def normalize(text):
        return "".join(text.casefold().replace("μ", "u").replace("×", "x").split())
    for p in stock:
        text = normalize(" ".join(str(p[c]) for c in OUT) + " " +
                         " ".join(r["批次ID"] for r in p["批次"]))
        if all(normalize(w) in text for w in words):
            yield p


def plan(p, need):
    ensure(need > 0, "需求件数须大于零")
    if p["识别"] == "待核":
        return "先确认器件身份，暂不抵扣或下单。"
    missing = max(0, need - p["可用件数"])
    if missing and p["待点批数"]:
        return f"按已核数还差 {missing} 件，先实点其余 {p['待点批数']} 批再决定补货。"
    if p["识别"] == "规格":
        return f"如规格兼容，缺口 {missing} 件。先核实封装、引脚和电气参数。"
    return f"核对实际用途与封装后可优先用库存。缺口 {missing} 件。"


def run(args, root=ROOT):
    if args.cmd in {"check", "find", "need"}:
        return process(args, root)
    # 从读账到更新全部派生文件都持有系统锁。关闭文件或进程退出时自动释放。
    with (root / ".stock.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("未能锁定账本，请等待其他写入结束后重试") from exc
        return process(args, root)


def process(args, root):
    tables = root / "data"
    parts = read_table(tables / "parts.csv", PARTS)
    photos = read_table(tables / "photos.csv", PHOTOS)
    events = read_table(tables / "events.csv", EVENTS)
    if args.cmd == "import-counts":
        add_counts(args.file, args.date, compute(parts, photos, events), events)
    if args.cmd in ACTIONS:
        # 身份可能在领用后被重新核对。只拦截新动作，保留当时已经发生的流水。
        if args.cmd in {"use", "return"}:
            part = next((p for p in parts if p["物料ID"] == args.part), None)
            ensure(part, f"{args.part} 物料不存在")
            ensure(part["识别"] != "待核", f"{args.part} 型号待核，暂不领用或退回")
        events.append(dict(zip(EVENTS, [args.id, args.date, ACTIONS[args.cmd],
                                        args.lot, args.part, args.qty, args.note])))
    stock = compute(parts, photos, events)
    if args.cmd in {"find", "need"}:
        matches = list(find(stock, args.keywords)) if args.cmd == "find" else [
            p for p in stock if p["物料ID"] == args.part]
        ensure(matches, "未找到。先查同规格库存，再考虑新增物料。")
        for p in matches:
            print(" · ".join(str(p[k]) for k in
                  ("物料ID", "品名", "品牌", "型号或丝印", "封装", "规格", "立创编号") if p[k]))
            print(f"  可用 {p['可用件数']} · {p['库存状态']} · 照片 {p['照片编号'] or '无'}")
            for lot in p["批次"]:
                balance = lot["余额"] if lot["余额"] is not None else "待点"
                print(f"  {lot['批次ID']}  {lot['依据']}  {balance}")
            if args.cmd == "need":
                print(plan(p, number(args.qty, "需求")))
        return
    generated = outputs(root, stock)
    if args.cmd == "check":
        for name, expected in generated.items():
            ensure((root / name).read_bytes() == expected, f"{name} 未同步，请先运行 build")
    else:
        sheet = root / "pending.csv"
        if sheet.is_file() and sheet.read_bytes() != generated["pending.csv"]:
            ensure(not any(row.get("实点数") for row in read_table(sheet, SHEET)),
                   "待点表里有已填的数量。先把它移到库外，再用 import-counts 导入")
        if args.cmd in ACTIONS or args.cmd == "import-counts":
            replace_file(tables / "events.csv", as_csv(events, EVENTS))
            print("已登记，本次只修改本地账本。")
        for name, data in generated.items():
            replace_file(root / name, data)
    print(f"照片 {len(photos)} · 批次 {sum(len(p['批次']) for p in stock)} · "
          f"物料 {len(stock)} · 已核 {sum(p['已核件数'] for p in stock)} 件 · "
          f"可用 {sum(p['可用件数'] for p in stock)} 件 · 待点 {sum(p['待点批数'] for p in stock)} 批")


if __name__ == "__main__":
    try:
        run(parser().parse_args())
    except (OSError, ValueError, csv.Error) as exc:
        sys.exit(f"检查未通过：{exc}")
