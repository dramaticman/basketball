"""批量导入账号到 accounts.yaml（几百条手工敲不现实）。

支持的输入：
  accounts.csv     带表头：key,login_id,password,name（key/name 可省略）
  accounts.txt     每行一条：login_id password [name]，逗号/空格/Tab/分号都能分隔

用法：
  python tools/import_accounts.py accounts.csv
  python tools/import_accounts.py accounts.txt --prefix acc --start 7
  python tools/import_accounts.py accounts.csv --overwrite     # key 已存在则覆盖密码

规则：
  - login_id 必须是纯数字（前导 0 不会丢，全程按字符串处理）
  - password 不能为空
  - key 缺省自动编号 accNNN，自动避开已占用的 key
  - 已存在的 key 默认跳过不覆盖；--overwrite 才更新
  - 导入前自动备份 accounts.yaml
"""

from __future__ import annotations

import argparse
import csv
import re
import shutil
import sys
import time
from pathlib import Path

import yaml

BASE = Path(__file__).resolve().parent.parent
ACCOUNTS = BASE / "accounts.yaml"

HEADER_ALIASES = {
    "key": "key", "账号": "key", "标识": "key",
    "login_id": "login_id", "id": "login_id", "账号id": "login_id",
    "account": "login_id", "user": "login_id", "username": "login_id",
    "password": "password", "密码": "password", "pwd": "password",
    "name": "name", "昵称": "name", "备注": "name",
}


def split_line(line: str) -> list[str]:
    """按逗号 / Tab / 分号 / 连续空格切分，保留引号内的内容不做特殊处理。"""
    for sep in (",", "\t", ";", "|"):
        if sep in line:
            return [p.strip().strip('"').strip("'") for p in line.split(sep)]
    return [p for p in re.split(r"\s+", line.strip()) if p]


def read_rows(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        return []

    first = split_line(lines[0])
    has_header = any(cell.lower() in HEADER_ALIASES for cell in first)
    rows: list[dict] = []
    if has_header:
        cols = [HEADER_ALIASES.get(c.lower(), "") for c in first]
        for i, ln in enumerate(lines[1:], start=2):
            cells = split_line(ln)
            rec = {"_line": i}
            for name, val in zip(cols, cells):
                if name:
                    rec[name] = val
            rows.append(rec)
    else:
        for i, ln in enumerate(lines, start=1):
            cells = split_line(ln)
            rec = {"_line": i}
            if len(cells) >= 2:
                # 无表头：第一列纯数字视为 login_id，否则视为 key,login_id,password
                if cells[0].isdigit():
                    rec["login_id"], rec["password"] = cells[0], cells[1]
                    if len(cells) >= 3:
                        rec["name"] = cells[2]
                else:
                    rec["key"], rec["login_id"] = cells[0], cells[1]
                    if len(cells) >= 3:
                        rec["password"] = cells[2]
                    if len(cells) >= 4:
                        rec["name"] = cells[3]
            rows.append(rec)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="批量导入账号")
    ap.add_argument("file", help="csv / txt 路径")
    ap.add_argument("--prefix", default="acc", help="自动编号前缀（默认 acc）")
    ap.add_argument("--start", type=int, default=None, help="自动编号起始值（默认顺延已有最大值+1）")
    ap.add_argument("--overwrite", action="store_true", help="key 已存在时覆盖密码")
    ap.add_argument("--dry-run", action="store_true", help="只校验不写文件")
    args = ap.parse_args()

    path = Path(args.file)
    if not path.exists():
        raise SystemExit(f"文件不存在: {path}")

    if ACCOUNTS.exists():
        data = yaml.safe_load(ACCOUNTS.read_text(encoding="utf-8")) or {}
    else:
        data = {}
    existing = data.setdefault("accounts", [])
    by_key = {str(a.get("key")): a for a in existing if a.get("key")}
    by_login = {str(a.get("login_id")): a for a in existing if a.get("login_id")}

    n = args.start
    if n is None:
        nums = [int(m.group(1)) for k in by_key if (m := re.fullmatch(re.escape(args.prefix) + r"(\d+)", k))]
        n = (max(nums) + 1) if nums else 1

    rows = read_rows(path)
    if not rows:
        raise SystemExit("文件里没有可解析的行")

    added, skipped, errors = [], [], []
    for rec in rows:
        line = rec.get("_line", "?")
        login_id = str(rec.get("login_id") or "").strip()
        password = str(rec.get("password") or "").strip()
        key = str(rec.get("key") or "").strip()
        name = str(rec.get("name") or "").strip()

        if not login_id or not password:
            errors.append((line, "缺少 login_id 或 password"))
            continue
        if not login_id.isdigit():
            errors.append((line, f"login_id 不是纯数字: {login_id!r}"))
            continue
        if not key:
            while f"{args.prefix}{n:03d}" in by_key:
                n += 1
            key = f"{args.prefix}{n:03d}"
            n += 1
        elif not re.fullmatch(r"[A-Za-z0-9_]+", key):
            errors.append((line, f"key 含非法字符: {key!r}"))
            continue

        if key in by_key:
            if args.overwrite:
                by_key[key]["password"] = password
                if name:
                    by_key[key]["name"] = name
                added.append((key, "覆盖"))
            else:
                skipped.append((key, "key 已存在"))
            continue
        if login_id in by_login:
            skipped.append((key, f"login_id 已存在（{by_login[login_id].get('key')}）"))
            continue

        item = {"key": key, "login_id": login_id, "password": password}
        if name:
            item["name"] = name
        item["enabled"] = True
        existing.append(item)
        by_key[key] = item
        by_login[login_id] = item
        added.append((key, "新增"))

    print(f"读取 {len(rows)} 行")
    print(f"处理 {len(added)} 条: " + ", ".join(f"{k}({how})" for k, how in added[:10])
          + (" ..." if len(added) > 10 else ""))
    if skipped:
        print(f"跳过 {len(skipped)} 条: " + ", ".join(f"{k}({why})" for k, why in skipped[:6])
              + (" ..." if len(skipped) > 6 else ""))
    if errors:
        print(f"错误 {len(errors)} 条:")
        for line, why in errors[:20]:
            print(f"  第{line}行: {why}")
    print(f"accounts.yaml 现有账号总数: {len(existing)}")

    if args.dry_run:
        print("--dry-run：未写入文件")
        return 0 if not errors else 1

    if ACCOUNTS.exists():
        bak = ACCOUNTS.with_suffix(f".yaml.bak.{time.strftime('%Y%m%d_%H%M%S')}")
        shutil.copy2(ACCOUNTS, bak)
        print(f"已备份: {bak.name}")

    ACCOUNTS.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
    print(f"已写入 {ACCOUNTS}")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
