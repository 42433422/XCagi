//! Like Codex state::runtime::memories, rank by usage and recency. Persy
//! retains per-kind decay and explicit confirmation instead of a hard cutoff.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn persy_strength(kind: &str, active: bool, confidence: f64, days: f64, hits: f64) -> f64 {
    let half_life = match kind {
        "preference" => 365.0,
        "entity" => 240.0,
        "episodic" => 90.0,
        _ => 120.0,
    };
    let retention = (-std::f64::consts::LN_2 * days.max(0.0) / half_life).exp();
    let boost = (hits.max(0.0).ln_1p() * 0.07).min(0.22);
    let score = confidence * 0.72 + retention * 0.28 + boost;
    (score * if active { 1.0 } else { 0.68 }).clamp(0.05, 1.0)
}

#[cfg(feature = "python")]
pub(crate) use python::{key, object};
#[cfg(feature = "python")]
pub use python::{memory_graph, merge_memory_graph};

#[cfg(feature = "python")]
mod python {
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet, PyString},
    };
    type Obj<'py> = Bound<'py, PyAny>;
    type Dict<'py> = Bound<'py, PyDict>;

    macro_rules! object {
        ($py:expr, $row:expr; $($key:ident),* $(; $($extra:ident : $value:expr),* $(,)?)?) => {{
            let obj = PyDict::new($py);
            $(let key = intern!($py, stringify!($key)); obj.set_item(key, $row.get_item(key)?)?;)*
            $($(obj.set_item(intern!($py, stringify!($extra)), $value)?;)*)?
            obj
        }};
        ($py:expr; $($key:ident : $value:expr),* $(,)?) => {{
            let obj = PyDict::new($py);
            $(obj.set_item(intern!($py, stringify!($key)), $value)?;)*
            obj
        }}
    }

    pub(crate) use object;

    /// The host supplies only authorized records and scoped, case-folded IDs.
    #[pyfunction]
    pub fn memory_graph<'py>(rows: &Bound<'py, PyAny>) -> PyResult<Dict<'py>> {
        let py = rows.py();
        let nodes = PyList::empty(py);
        let edges = PyList::empty(py);
        let entities = PyDict::new(py);
        let topics = PyDict::new(py);
        let mut active = 0usize;
        macro_rules! edge {
            ($src:expr,$dst:expr,$kind:expr,$label:expr,$weight:expr $(,$role:expr)?) => {{
                let parts = (intern!(py, "edge"), $src, $dst $(,$role)?);
                let id = intern!(py, ":").call_method1(intern!(py,"join"), (parts,))?;
                let edge = object!(py; id:id, source:$src, target:$dst, type:$kind, label:$label, weight:$weight);
                edges.append(edge)?;
            }}
        }
        for item in rows.try_iter()? {
            let item = item?;
            let (row, node, id, kind, links, confirmed) =
                item.extract::<(Dict, Dict, Obj, Obj, Obj, bool)>()?;
            active += usize::from(confirmed);
            let metadata = object!(py, row; memory_id, memory_type, status, scope, confidence,
                source, created_at, updated_at, last_recalled_at, revision, recorded_at_utc,
                recall_count, requires_user_confirmation);
            node.set_item(intern!(py, "metadata"), metadata)?;
            nodes.append(node)?;
            let count = topics
                .get_item(&kind)?
                .map_or(Ok(0), |n| n.extract::<usize>())?;
            topics.set_item(&kind, count + 1)?;
            let source = intern!(py, "memory-topic:").add(&kind)?;
            let groups = intern!(py, "groups");
            edge!(&source, &id, groups, intern!(py, "包含"), 0.52);
            for link in links.try_iter()? {
                let link = link?;
                let (entity, name, title, ty, role) =
                    link.extract::<(Obj, Obj, Obj, Obj, Obj)>()?;
                if !entities.contains(&entity)? {
                    let summary = match ty.extract::<&str>()? {
                        "person" => intern!(py, "人物 · 关联记忆"),
                        "place" => intern!(py, "地点 · 关联记忆"),
                        "organization" => intern!(py, "组织 · 关联记忆"),
                        "preference" => intern!(py, "偏好 · 关联记忆"),
                        "concept" => intern!(py, "概念 · 关联记忆"),
                        _ => intern!(py, "实体 · 关联记忆"),
                    };
                    let meta = object!(py; topic_kind:intern!(py,"entity"), entity_type:ty, entity_name:name);
                    let node = object!(py; id:&entity, label:title, type:intern!(py,"topic"),
                        summary:summary, size:27, strength:0.62, metadata:meta);
                    entities.set_item(&entity, node)?;
                }
                let (label, weight) = match role.extract::<&str>().unwrap_or_default() {
                    "subject" => (intern!(py, "主体"), 0.6),
                    "object" => (intern!(py, "关联"), 0.46),
                    _ => (intern!(py, "相关"), 0.46),
                };
                edge!(&entity, &id, &role, label, weight, &role);
            }
        }
        let total = nodes.len();
        for (topic, count) in topics.iter() {
            let count = count.extract::<usize>()?;
            let id = intern!(py, "memory-topic:").add(&topic)?;
            let label = match topic.extract::<&str>().unwrap_or_default() {
                "preference" => "偏好",
                "entity" => "人物与事实",
                "episodic" => "经历",
                _ => "记忆",
            };
            let node = object!(py; id:&id, label:label, type:"topic", summary:format!("{count} 条相关记忆"),
                size:29+(count*2).min(12), strength:(0.5+count as f64/20.0).min(1.0),
                metadata:object!(py; topic_kind:"memory_type", memory_type:topic));
            nodes.append(node)?;
            let root = intern!(py, "persy:persy-knowledge");
            edge!(root, &id, "memory_topic", "记忆主题", 0.66);
        }
        for (_, node) in entities.iter() {
            nodes.append(node)?;
        }
        let stats = object!(py; memory_count:total, active_memory_count:active,
            pending_memory_count:total-active, entity_count:entities.len());
        Ok(object!(py;success:true, nodes:nodes, edges:edges, stats:stats))
    }

    pub(crate) fn key<'py>(
        row: &Dict<'py>,
        field: &Bound<'py, PyString>,
    ) -> PyResult<Bound<'py, PyString>> {
        match row.get_item(field)? {
            Some(v) if v.is_instance_of::<PyString>() => Ok(v.cast_into::<PyString>()?),
            Some(v) if v.is_truthy()? => v.str(),
            _ => Ok(intern!(row.py(), "").clone()),
        }
    }

    #[pyfunction]
    pub fn merge_memory_graph<'py>(
        nodes: &Bound<'py, PyList>,
        edges: &Bound<'py, PyList>,
        more_nodes: &Bound<'py, PyAny>,
        more_edges: &Bound<'py, PyAny>,
        limit: usize,
    ) -> PyResult<()> {
        let py = nodes.py();
        let id_key = intern!(py, "id");
        let source = intern!(py, "source");
        let target = intern!(py, "target");
        let known = PySet::empty(py)?;
        let seen = PySet::empty(py)?;
        for (base, extra, ids, is_edge) in [
            (nodes, more_nodes, &known, false),
            (edges, more_edges, &seen, true),
        ] {
            for row in base {
                ids.add(key(row.cast::<PyDict>()?, id_key)?)?;
            }
            for row in extra.try_iter()? {
                let row = row?;
                if !is_edge && (base.len() >= limit || !row.is_instance_of::<PyDict>()) {
                    break;
                }
                let Ok(row) = row.cast::<PyDict>() else {
                    continue;
                };
                if is_edge
                    && (!known.contains(key(row, source)?)?
                        || !known.contains(key(row, target)?)?)
                {
                    continue;
                }
                let id = key(row, id_key)?;
                if id.is_truthy()? {
                    if ids.contains(&id)? {
                        continue;
                    }
                    ids.add(id)?;
                } else if !is_edge {
                    continue;
                }
                base.append(row.copy()?)?;
            }
        }
        Ok(())
    }
}
