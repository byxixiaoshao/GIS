"""就业情报检索 CLI：结构化 JSON 输出（供信息栈接入）。

用法：
  python3 scripts/query_cli.py summary
  python3 scripts/query_cli.py policy --keyword 就业 --limit 10
  python3 scripts/query_cli.py industry --industry 新能源 --limit 10
  python3 scripts/query_cli.py major --keyword 人工智能
"""
import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD = os.path.dirname(_HERE)
sys.path.insert(0, _MOD)

from ingest import db as dbm
from ingest import query as q

HANDLERS = {
    "policy": q.search_policy,
    "industry": q.search_industry,
    "occupation": q.search_occupation,
    "major": q.search_major,
    "major_outcome": q.search_major_outcome,
    "occupation_map": q.search_occupation_map,
    "recruitment": q.search_recruitment,
    "regional": q.search_regional,
}


def main():
    """CLI 查询入口（按参数查询就业/专业/行业表并打印）。"""
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["summary", "policy", "industry", "occupation",
                                    "major", "major_outcome", "occupation_map",
                                    "recruitment", "regional", "link", "quality_gate"])
    ap.add_argument("--keyword", default="")
    ap.add_argument("--region", default="")
    ap.add_argument("--industry", default="")
    ap.add_argument("--source", default="")
    ap.add_argument("--metric", default="")
    ap.add_argument("--type", dest="rtype", default="")
    ap.add_argument("--relation", default="")
    ap.add_argument("--major", default="")
    ap.add_argument("--occupation", default="")
    ap.add_argument("--limit", type=int, default=30)
    args = ap.parse_args()

    conn = dbm.connect()
    if args.cmd == "summary":
        out = q.summary(conn)
    elif args.cmd == "quality_gate":
        out = q.quality_gate(conn)
    elif args.cmd == "link":
        out = q.link(conn, major=args.major, occupation=args.occupation,
                    industry=args.industry, region=args.region)
        g = q.quality_gate(conn)
        out["recommendation_allowed"] = g["recommendation_allowed"]
        out["note"] = g["note"]
        out["college_reference"] = g["college_reference"]
    else:
        fn = HANDLERS[args.cmd]
        if args.cmd == "policy":
            out = fn(conn, keyword=args.keyword, region=args.region,
                     industry=args.industry, source=args.source, limit=args.limit)
        elif args.cmd == "industry":
            out = fn(conn, industry=args.industry, metric=args.metric,
                     keyword=args.keyword, limit=args.limit)
        elif args.cmd == "occupation":
            out = fn(conn, keyword=args.keyword, region=args.region, limit=args.limit)
        elif args.cmd == "major":
            out = fn(conn, keyword=args.keyword, major_type=args.rtype, limit=args.limit)
        elif args.cmd == "major_outcome":
            out = fn(conn, keyword=args.keyword, major_type=args.rtype, limit=args.limit)
        elif args.cmd == "occupation_map":
            out = fn(conn, keyword=args.keyword, industry=args.industry,
                     relation_type=args.relation, limit=args.limit)
        elif args.cmd == "recruitment":
            out = fn(conn, keyword=args.keyword, recruit_type=args.rtype,
                     region=args.region, limit=args.limit)
        else:
            out = fn(conn, keyword=args.keyword, region=args.region,
                     industry=args.industry, limit=args.limit)
    conn.close()
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
