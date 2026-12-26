"""参考交付模板：生成"院校参考表 / 专业参考表" HTML。

unlocked=False：固定免责声明 + "参考层未解锁"标识；不含推荐结论（无冲稳保/建议）。
数据来源：query_chain（只读联查，带 province/year/category/batch/evidence_id/data_year）。

用法：
    python scripts/reference_template.py 北京大学 --out /tmp/ref.html
"""
import argparse
import html as H
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.query_chain import query_chain  # noqa: E402

DISCLAIMER = "参考层未解锁 · 仅数据参考 · 不构成报考建议"
FOOTER = ("数据来源：公开官方/权威渠道聚合（省考试院/教育部/阳光高考/掌上高考）。"
          "参考层未解锁，不含推荐结论；数据缺口标 missing/blocked，禁止补造。")


def _esc(v):
    return H.escape(str(v if v not in (None, "") else "—"))


def gen_reference_html(university_name, province=None, year=None, out=None):
    """生成院校参考表 + 专业参考表 HTML（不含推荐结论）。"""
    chain = query_chain(university_name, province, year)
    rows = []
    if chain["status"] == "ok":
        school = chain["school"]
        # 院校参考表（1 行：学校信息）
        rows.append(f"""<tr>
          <td>{_esc(school['university_name'])}</td><td>{_esc(school['province'])}</td>
          <td>{_esc(school['national_code'])}</td><td>{_esc(school['level_official'])}</td>
          <td>{_esc(school['tier'])}</td><td>{_esc(school['code_status'])}</td>
          <td>{_esc(school['official_url'])}</td></tr>""")
        # 专业参考表（专业/选科/最低分/位次/计划/录取）
        major_rows = "".join(
            f"""<tr><td>{_esc(m.get('province'))}</td><td>{_esc(m.get('year'))}</td>
              <td>{_esc(m.get('category'))}</td><td>{_esc(m.get('batch'))}</td>
              <td>{_esc(m.get('special_batch'))}</td><td>{_esc(m.get('major_name'))}</td>
              <td>{_esc(m.get('subject_req'))}</td><td>{_esc(m.get('min_score'))}</td>
              <td>{_esc(m.get('min_rank'))}</td><td>{_esc(m.get('admit_count'))}</td>
              <td>{_esc(m.get('data_quality'))}</td><td>{_esc((m.get('evidence_id') or '')[:8])}</td></tr>"""
            for m in chain["majors"][:30])
    else:
        school = chain.get("school", {"university_name": university_name, "province": "", "national_code": "",
                                      "level_official": "", "tier": "", "code_status": "",
                                      "official_url": ""})
        rows.append(f"<tr><td colspan=7>{_esc(university_name)}：{_esc(chain['reason'] or 'blocked')}（缺项 fail-closed）</td></tr>")
        major_rows = (f"<tr><td colspan=12 class=mut>联查 {_esc(chain['reason'] or 'blocked')}，"
                      f"缺项 {_esc(chain.get('missing_count', 0))} 项；禁止补造。</td></tr>")

    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>院校参考表 · {_esc(university_name)}</title>
<style>
body{{font-family:system-ui,sans-serif;margin:1rem;color:#222}}
h1{{font-size:1.3rem}} h2{{font-size:1.05rem;border-left:4px solid #b91c1c;padding-left:.5rem}}
.disc{{background:#fee2e2;border:1px solid #ef4444;color:#991b1b;padding:.6rem;border-radius:8px;font-weight:600}}
table{{width:100%;border-collapse:collapse;font-size:.85rem;margin:.4rem 0}}
th,td{{border:1px solid #ddd;padding:.35rem .5rem;text-align:left}}
th{{background:#f3f4f6}} .mut{{color:#888}}
footer{{color:#888;font-size:.8rem;margin-top:1rem}}
</style></head><body>
<div class="disc">⚠ {DISCLAIMER}</div>
<h1>院校参考表 · {_esc(university_name)}</h1>
<table><thead><tr><th>院校</th><th>省份</th><th>国标码</th><th>层次</th><th>分层</th><th>代码状态</th><th>官网</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
<h2>专业参考表（近 3 可用年 · 特殊批次单列 · 缺项标 blocked）</h2>
<table><thead><tr><th>省份</th><th>年份</th><th>科类</th><th>批次</th><th>特殊批次</th><th>专业</th><th>选科要求</th><th>最低分</th><th>最低位次</th><th>录取数</th><th>质量</th><th>证据</th></tr></thead>
<tbody>{major_rows}</tbody></table>
<footer>{FOOTER}</footer>
</body></html>"""
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(html)
    return html


def main():
    ap = argparse.ArgumentParser(description="参考交付模板（HTML）")
    ap.add_argument("university")
    ap.add_argument("--province", default=None)
    ap.add_argument("--year", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    gen_reference_html(a.university, a.province, a.year, a.out or f"/tmp/ref_{a.university}.html")


if __name__ == "__main__":
    main()
