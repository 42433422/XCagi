//! Business ratios require an explicit operand order. Unlike a context-window
//! gauge, a relative percentage may exceed 100 and has no implicit denominator.
use super::{LazyLock, Regex};
#[cfg(feature = "python")]
use pyo3::prelude::*;

grammar! {
    COMPARE = r"哪个多|哪个少|谁多|谁少|多多少|少多少|差多少|相差|差值|差额|高多少|低多少|多出多少|少出多少|对比|比较";
    LESS = r"哪个少|谁少|少多少|低多少|少出多少";
    MORE = r"哪个多|谁多|多多少|高多少|多出多少";
    RATIO = r"占比|百分比|百分之|百分点|比例|比率|占几成|几成|占多少|占总|率是多少|在架率|下架率|成功率|失败率";
    SUM = r"合计|合起来|总和|相加|求和|一共";
    EXTRA = r"几倍|倍数|相减|平均|排序|排名|最多|最少|最高|最低|超过|有没有";
    DENOMINATOR = r"^的?(?:商品|任务)?(?:数量|个数|数)?(?:是|为|占[到了]?)(?:全部|已核验)?$";
    POINTS = r"^(?:商品|任务)?的?(?:占比|率)?(?:相?差|高|低|多|少)(?:多少|几)?个?百分点[？?。]?$";
    JOIN = r"^(?:商品|任务)?(?:率|占比)?[和与及、，,比]$";
}
type Field = (&'static str, &'static str);
type Category = (&'static str, &'static str, &'static [&'static str]);
pub(crate) const MARKET: &[Category] = &[
    ("listed", "在架", &["在架", "上架"]),
    ("pending", "待审", &["待审", "待审核", "审核中"]),
    ("restricted", "受限", &["受限", "限制"]),
    ("delisted", "下架", &["下架"]),
];
pub(crate) const DELIVERY: &[Category] = &[
    (
        "standard",
        "购买交付",
        &["购买交付", "买断交付", "正式交付", "购买"],
    ),
    ("trial", "体验交付", &["体验交付", "试用交付", "体验"]),
    ("custom", "定制工单", &["定制工单", "定制交付", "定制"]),
];
const TASKS: &[Category] = &[
    ("verified", "已核验成功", &["成功"]),
    ("failed", "失败", &["失败"]),
];

#[cfg_attr(feature = "python", pyfunction)]
pub fn requests_arithmetic(text: &str) -> bool {
    [&COMPARE, &RATIO, &SUM, &EXTRA]
        .iter()
        .any(|re| re.is_match(text))
}

fn operands(text: &str) -> Option<(&'static str, Vec<Field>)> {
    static STATUS: LazyLock<Regex> = LazyLock::new(|| {
        let mut names = MARKET
            .iter()
            .chain(TASKS)
            .flat_map(|c| c.2)
            .copied()
            .collect::<Vec<_>>();
        names.sort_by_key(|name| std::cmp::Reverse(name.len()));
        Regex::new(&names.join("|")).unwrap()
    });
    let mut values = Vec::new();
    let mut start = None;
    let mut end = 0;
    let mut relative = false;
    let mut separate = text.contains("分别") || text.contains("各占");
    for m in STATUS.find_iter(text) {
        let &(key, label, _) = MARKET
            .iter()
            .chain(TASKS)
            .find(|c| c.2.contains(&m.as_str()))?;
        if values.contains(&(key, label)) {
            return None;
        }
        if start.is_some() {
            let gap = &text[end..m.start()];
            if relative {
                return None;
            }
            relative = values.len() == 1 && DENOMINATOR.is_match(gap);
            if !relative && !JOIN.is_match(gap) {
                return None;
            }
            separate |= gap.contains('率') || gap.contains("占比");
        }
        start.get_or_insert(m.start());
        end = m.end();
        values.push((key, label));
    }
    let complement = text[..start?].ends_with('非');
    let sum = SUM.is_match(text);
    let points = text.contains("百分点");
    let op = match (relative, complement, sum, points) {
        (true, false, false, false) => "relative",
        (false, true, false, false) if values.len() == 1 => "complement",
        (false, false, true, false) => "sum",
        (false, false, false, true) if values.len() == 2 && POINTS.is_match(&text[end..]) => {
            "points"
        }
        (false, false, false, false) if values.len() == 1 || separate => "share",
        _ => return None,
    };
    Some((op, values))
}

type Request = (
    &'static str,
    Vec<Field>,
    bool,
    Vec<(&'static str, Vec<Field>)>,
);
#[cfg_attr(feature = "python", pyfunction)]
pub fn metric_request(text: &str) -> Option<Request> {
    let ratio = RATIO.is_match(text);
    if EXTRA.is_match(text) || (!ratio && SUM.is_match(text)) {
        return None;
    }
    let (op, fields) = if ratio {
        operands(text)?
    } else {
        ("", Vec::new())
    };
    let mut pairs = Vec::new();
    if op != "points" && COMPARE.is_match(text) {
        if text.contains('非') {
            return None;
        }
        for (source, categories) in [("market", MARKET), ("delivery", DELIVERY)] {
            let mut selected = categories
                .iter()
                .filter(|c| c.2.iter().any(|a| text.contains(a)))
                .map(|c| (c.0, c.1))
                .collect::<Vec<_>>();
            if source == "market"
                && selected.len() == 1
                && (text.contains("总数") || text.contains("总商品"))
            {
                selected.insert(0, ("total", "商品总数"));
            }
            if selected.len() == 2 {
                pairs.push((source, selected));
            }
        }
        if pairs.is_empty() {
            return None;
        }
    }
    (ratio || !pairs.is_empty()).then(|| {
        (
            op,
            fields,
            !pairs.is_empty() && LESS.is_match(text) && !MORE.is_match(text),
            pairs,
        )
    })
}

#[cfg(feature = "python")]
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(requests_arithmetic, m)?)?;
    m.add_function(wrap_pyfunction!(metric_request, m)?)?;
    m.add("MARKET_CATEGORIES", MARKET.to_vec())?;
    m.add("DELIVERY_CATEGORIES", DELIVERY.to_vec())
}

#[test]
fn operand_order_and_ambiguity() {
    let (op, fields, ..) = metric_request("失败任务占成功任务的百分比").unwrap();
    assert_eq!(
        (op, fields[0].0, fields[1].0),
        ("relative", "failed", "verified")
    );
    for msg in [
        "在架和上架占比",
        "成功率和失败率合计差几个百分点",
        "在架占下架和待审比例",
    ] {
        assert!(metric_request(msg).is_none());
    }
}
