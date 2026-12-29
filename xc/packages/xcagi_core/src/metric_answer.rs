//! Codex TokenUsage checks the denominator before computing its gauge. A
//! business comparison also needs the requested operand order and must not
//! clamp relative percentages. Keep host integers exact until true division.
use crate::{
    context::{Meter, View},
    dialogue::metrics::{metric_request, DELIVERY, MARKET},
    memory_graph::object,
};
use pyo3::{intern, prelude::*, types::PyDict};
type Value<'p> = Bound<'p, PyAny>;
type Field = (&'static str, &'static str);
type Answer = (&'static str, String, Vec<String>);

fn percent(part: &Value<'_>, whole: &Value<'_>) -> PyResult<String> {
    let value = part.mul(100)?.div(whole)?;
    let decimal = value.call_method1(intern!(part.py(), "__format__"), (".2f",))?;
    let text = decimal.extract::<&str>()?;
    Ok(text.trim_end_matches('0').trim_end_matches('.').into())
}

#[pyfunction]
fn metric_percentage(part: &Value<'_>, whole: &Value<'_>) -> PyResult<Option<String>> {
    Ok(if whole.gt(0)? {
        Some(format!("{}%", percent(part, whole)?))
    } else {
        None
    })
}

fn count<'p>(rows: &Value<'p>, source: &str, key: &'static str) -> PyResult<Value<'p>> {
    if source == "market" {
        rows.field("market")?.field("counts")?.field(key)
    } else {
        rows.field("delivery")?.field(key)?.field("total")
    }
}

fn task_counts<'p>(rows: &Value<'p>) -> PyResult<Option<[Value<'p>; 3]>> {
    let tasks = rows.field("tasks")?;
    let whole = tasks.field("checked")?;
    let failed = tasks.field("failed")?;
    if !whole.integer() || !failed.is_list() {
        return Ok(None);
    }
    let failed = failed.len()?.into_pyobject(rows.py())?.into_any();
    Ok(Some([whole, failed, tasks.field("verified")?]))
}

fn ratio(op: &str, fields: &[Field], rows: &Value<'_>) -> PyResult<Option<(String, Vec<String>)>> {
    let relative = op == "relative";
    let task = matches!(fields[0].0, "verified" | "failed");
    let notice = |s| Ok(Some((s, vec![])));
    let mut values = Vec::new();
    let (mut whole, mut name) = if task {
        let Some([whole, failed, verified]) = task_counts(rows)? else {
            return Ok(None);
        };
        if failed.gt(&whole)? {
            return Ok(None);
        }
        let other = whole.sub(&failed)?;
        for &(key, label) in fields {
            let value = match key {
                "failed" => failed.clone(),
                "verified" if verified.integer() && verified.ge(0)? && verified.le(&other)? => {
                    verified.clone()
                }
                "verified" if fields.len() == 1 && op != "complement" => {
                    if whole.eq(0)? {
                        return notice("最近任务总数为 0，无法计算比例。".into());
                    }
                    let pct = percent(&other, &whole)?;
                    return notice(format!(
                        "缺少核验结果，成功率未知。非失败 {other} 个，占比 {pct}%。"
                    ));
                }
                _ => return Ok(None),
            };
            values.push((label.to_owned(), value));
        }
        (whole, String::from("最近任务总数"))
    } else {
        for &(key, label) in fields {
            let n = count(rows, "market", key)?;
            if !n.integer() || n.lt(0)? {
                return Ok(None);
            }
            values.push((label.to_owned(), n));
        }
        (count(rows, "market", "total")?, String::from("商品总数"))
    };
    let mut total = values[0].1.clone();
    for (_, v) in &values[1..] {
        total = total.add(v)?;
    }
    if !(relative && whole.is_none()) && (!whole.integer() || total.gt(&whole)?) {
        return Ok(None);
    }
    if relative {
        let Some(last) = values.pop() else {
            return Ok(None);
        };
        (name, whole) = last;
        if task {
            name.push_str("任务")
        }
    }
    if whole.eq(0)? {
        return notice(format!("{name}为 0，无法计算占比。"));
    }
    if op == "points" {
        let [(a, x), (b, y)] = values.as_slice() else {
            return Ok(None);
        };
        let gap = percent(&x.sub(y)?.abs()?, &whole)?;
        let formula = format!("|{x} - {y}| / {whole} × 100 = {gap}");
        return Ok(Some((
            format!("{a}与{b}占比相差 {gap} 个百分点（{formula}）。"),
            vec![formula],
        )));
    }
    if op == "complement" {
        values[0].0.insert(0, '非');
        values[0].1 = whole.sub(&values[0].1)?;
    } else if op == "sum" {
        let labels: Vec<_> = fields.iter().map(|v| v.1).collect();
        values = vec![(labels.join("和") + "合计", total)];
    }
    let (mut clauses, mut formulas) = (Vec::new(), Vec::new());
    for (label, n) in values {
        let pct = percent(&n, &whole)?;
        let prefix = match (task && op == "share", label.as_str()) {
            (true, "失败") => format!("最近 {whole} 个任务中失败 {n} 个，失败率"),
            (true, _) => format!("最近 {whole} 个任务中{label}率"),
            _ => format!("{label} {n} 个，占{name} {whole} 的"),
        };
        clauses.push(format!("{prefix} {pct}%（{n} / {whole}）"));
        formulas.push(format!("{n} / {whole} = {pct}%"));
    }
    Ok(Some((clauses.join("；") + "。", formulas)))
}

#[pyfunction]
fn metric_answer(text: &str, rows: &Value<'_>) -> PyResult<Option<Answer>> {
    let Some((op, fields, less, pairs)) = metric_request(text) else {
        return Ok(None);
    };
    let (mut lines, mut formulas) = (Vec::new(), Vec::new());
    for (source, pair) in &pairs {
        let [(ka, mut a), (kb, mut b)] = pair.as_slice() else {
            continue;
        };
        let (mut x, mut y) = (count(rows, source, ka)?, count(rows, source, kb)?);
        if !x.integer() || !y.integer() || x.lt(0)? || y.lt(0)? {
            continue;
        }
        let unit = if *source == "market" { "个" } else { "单" };
        if x.lt(&y)? {
            std::mem::swap(&mut a, &mut b);
            std::mem::swap(&mut x, &mut y);
        }
        let diff = x.sub(&y)?;
        let formula = format!("{x} - {y} = {diff}");
        lines.push(if diff.eq(0)? {
            format!("{a}与{b}一样多，均为 {x} {unit}（差值 0）。")
        } else if less {
            format!("{b}更少，比{a}少 {diff} {unit}（{formula}）。")
        } else {
            format!("{a}更多，比{b}多 {diff} {unit}（{formula}）。")
        });
        formulas.push(formula);
    }
    if !pairs.is_empty() && lines.is_empty() {
        return Ok(None);
    }
    let kind = if op.is_empty() {
        "compare"
    } else {
        let Some((line, math)) = ratio(op, &fields, rows)? else {
            return Ok(None);
        };
        lines.push(line);
        formulas.extend(math);
        if pairs.is_empty() {
            "ratio"
        } else {
            "combined"
        }
    };
    Ok(Some((kind, lines.join("\n"), formulas)))
}

#[pyfunction]
fn derived_metrics<'p>(rows: &Value<'p>) -> PyResult<Bound<'p, PyDict>> {
    let py = rows.py();
    let out = PyDict::new(py);
    for (source, categories) in [("market", MARKET), ("delivery", DELIVERY)] {
        let market = source == "market";
        let mut total = if market {
            count(rows, source, "total")?
        } else {
            rows.constant(0)
        };
        if !total.integer() || total.lt(0)? {
            continue;
        }
        let values = PyDict::new(py);
        for &(key, label, _) in categories {
            let n = count(rows, source, key)?;
            if n.integer() {
                if !market {
                    total = total.add(&n)?;
                }
                values.set_item(label, n)?;
            }
        }
        if !market && values.is_empty() {
            continue;
        }
        let ratios = PyDict::new(py);
        let summary = if market {
            object!(py; ratios_of_total:&ratios)
        } else {
            object!(py; sum_total:&total, ratios_of_sum:&ratios)
        };
        if !values.is_empty() {
            let ranking = pyo3::types::PyList::empty(py);
            let mut ordered: Vec<Value<'p>> = Vec::new();
            for (label, n) in values.iter() {
                ratios.set_item(&label, metric_percentage(&n, &total)?)?;
                let mut index = 0;
                for prior in &ordered {
                    if n.gt(prior)? {
                        break;
                    }
                    index += 1;
                }
                ranking.insert(index, object!(py; name:label, count:&n))?;
                ordered.insert(index, n);
            }
            summary.set_item("ranking_desc", ranking)?;
        }
        if let (Some(a), Some(b)) = (values.get_item("在架")?, values.get_item("下架")?) {
            let more = match a.compare(&b)? {
                std::cmp::Ordering::Greater => "在架",
                std::cmp::Ordering::Less => "下架",
                _ => "一样多",
            };
            let diff = a.sub(&b)?.abs()?;
            let pair = object!(py; listed:a, delisted:b, diff:diff, more:more);
            summary.set_item("listed_vs_delisted", pair)?;
        }
        out.set_item(source, summary)?;
    }
    if let Some([whole, failed, verified]) = task_counts(rows)? {
        let ratio = metric_percentage(&failed, &whole)?;
        let summary =
            object!(py; checked:whole, failed:failed, verified:verified, failed_ratio:ratio);
        out.set_item("tasks", summary)?;
    }
    Ok(out)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(metric_answer, m)?)?;
    m.add_function(wrap_pyfunction!(metric_percentage, m)?)?;
    m.add_function(wrap_pyfunction!(derived_metrics, m)?)
}
