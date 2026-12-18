//! Interpret the bundled JSON Schema before a recipe can enter the runtime.
//! Authorization to deploy is deliberately a second, stricter check than listing a template.
use super::*;
use anyhow::{bail, ensure, Context};
use std::collections::HashSet;

fn path_component(s: &str) -> bool {
    !s.is_empty()
        && !matches!(s, "." | "..")
        && !s.contains(['/', '\\', ':'])
        && !s.chars().any(char::is_control)
}
fn id_ok(s: &str) -> bool {
    path_component(s)
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}
fn hex(s: &str, n: usize) -> bool {
    s.len() == n && s.bytes().all(|b| b.is_ascii_hexdigit())
}

fn strict_url(field: &Value) -> anyhow::Result<reqwest::Url> {
    let u = reqwest::Url::parse(field.as_str().context("not a URL")?)?;
    ensure!(
        u.scheme() == "https"
            && u.host_str().is_some()
            && u.username().is_empty()
            && u.password().is_none()
            && u.fragment().is_none()
            && u.query().is_none(),
        "recipes require HTTPS URLs without credentials, parameters or fragments"
    );
    Ok(u)
}

pub(super) fn parse(input: &str) -> anyhow::Result<Vec<Value>> {
    let mut data: Value = serde_json::from_str(input)?;
    let models = data
        .get_mut("models")
        .and_then(Value::as_array_mut)
        .context("missing catalog models")?;
    ensure!(!models.is_empty(), "empty catalog");
    let schema: Value =
        serde_json::from_str(include_str!("../../contracts/model-manifest.schema.json"))?;
    let validator = jsonschema::validator_for(&schema)
        .map_err(|_| anyhow::anyhow!("invalid embedded schema"))?;
    let mut ids = HashSet::new();
    for m in models.iter() {
        if let Err(e) = validator.validate(m) {
            bail!("invalid manifest at {}", e.instance_path());
        }
        let mid = m["id"].as_str().unwrap();
        ensure!(
            id_ok(mid) && ids.insert(mid),
            "invalid or duplicate model id"
        );
        let env = &m["pinnedEnv"];
        strict_url(&env["repoUrl"])?;
        let mut node_names = HashSet::new();
        for node in env["customNodes"].as_array().into_iter().flatten() {
            strict_url(&node["repoUrl"])?;
            let name = node["name"].as_str().unwrap();
            ensure!(
                id_ok(name) && node_names.insert(name),
                "invalid custom node name"
            );
        }
        let mut variants = HashSet::new();
        for v in m["variants"].as_array().unwrap() {
            let vid = v["id"].as_str().unwrap();
            ensure!(
                id_ok(vid) && variants.insert(vid),
                "invalid or duplicate variant id"
            );
            let mut files = HashSet::new();
            let mut paths = HashSet::new();
            let mut sum = 0u64;
            for f in v["files"].as_array().unwrap() {
                let fid = f["id"].as_str().unwrap();
                let path = f["driveRelativePath"].as_str().unwrap();
                let file = f["filename"].as_str().unwrap();
                let last = file.to_ascii_lowercase();
                ensure!(
                    id_ok(fid)
                        && files.insert(fid)
                        && paths.insert(path.to_ascii_lowercase())
                        && path.split('/').all(path_component)
                        && path.rsplit('/').next() == Some(file)
                        && ![".part", ".tmp", ".aria2"]
                            .iter()
                            .any(|suffix| last.ends_with(suffix)),
                    "invalid weight path or duplicate entry"
                );
                strict_url(&f["downloadUrl"])?;
                if let Some(sha) = f.get("sha256") {
                    ensure!(hex(sha.as_str().unwrap_or_default(), 64), "invalid SHA-256");
                }
                sum = sum
                    .checked_add(f["sizeBytes"].as_u64().context("size outside u64 range")?)
                    .context("weight size overflow")?;
            }
            ensure!(
                Some(sum) == v["totalSizeBytes"].as_u64(),
                "inconsistent variant totalSizeBytes"
            );
        }
        let mut tasks = HashSet::new();
        for task in m["tasks"].as_array().unwrap() {
            let id = task["id"].as_str().unwrap();
            ensure!(
                id_ok(id) && tasks.insert(id),
                "invalid or duplicate task id"
            );
            let mut inputs = HashSet::new();
            for input in task["inputs"].as_array().unwrap() {
                let key = input["key"].as_str().unwrap();
                ensure!(
                    id_ok(key) && inputs.insert(key),
                    "invalid or duplicate input key"
                );
            }
        }
    }
    Ok(std::mem::take(models))
}

/// An unresolved sample remains visible. Neither its optimistic label nor its
/// hash-shaped example values are sufficient authorization to allocate a VM.
pub(super) fn pinned(input: &Value) -> bool {
    let m = &input["manifest"];
    let env = &m["pinnedEnv"];
    let commit = |s: &Value| hex(s.as_str().unwrap_or_default(), 40);
    if !commit(&env["engineCommit"])
        || !env["customNodes"]
            .as_array()
            .into_iter()
            .flatten()
            .all(|n| commit(&n["commit"]))
    {
        return false;
    }
    let mut seen = HashSet::new();
    for pkg in env["pythonPackages"].as_array().unwrap() {
        let Some((name, ver)) = pkg.as_str().unwrap_or_default().split_once("==") else {
            return false;
        };
        if !id_ok(name)
            || !name.as_bytes()[0].is_ascii_alphanumeric()
            || !seen.insert(name.to_ascii_lowercase())
            || !ver.as_bytes().first().is_some_and(u8::is_ascii_digit)
            || !ver
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b".+!_-".contains(&b))
        {
            return false;
        }
    }
    input["variant"]["files"]
        .as_array()
        .unwrap()
        .iter()
        .all(|f| {
            let Ok(url) = strict_url(&f["downloadUrl"]) else {
                return false;
            };
            if url.host_str() == Some("huggingface.co") {
                let fields: Vec<_> = url.path().split('/').collect();
                fields.len() >= 6
                    && fields[3] == "resolve"
                    && hex(fields[4], 40)
                    && !fields[5].is_empty()
            } else {
                m["recipeStatus"] != "template_needs_pin" && f["sha256"].is_string()
            }
        })
}

/// Construct the report here, not from a remote 'passed' boolean. Absence of
/// a stat record is missing; malformed observations can never yield success.
pub(super) fn report(input: &Value, stats: &Value) -> anyhow::Result<Value> {
    let mut by_id = std::collections::HashMap::new();
    for item in stats.as_array().context("stat response not array")? {
        let id = item["fileId"].as_str().context("missing fileId")?;
        ensure!(by_id.insert(id, item).is_none(), "duplicate observation");
    }
    let mut out = vec![];
    let mut count = 0usize;
    let mut missing = 0u64;
    let root = input["config"]["driveModelsRoot"]
        .as_str()
        .unwrap()
        .trim_end_matches('/');
    for f in input["variant"]["files"].as_array().unwrap() {
        let id = f["id"].as_str().unwrap();
        let s = by_id.remove(id).unwrap_or(&Value::Null);
        let expected = f["sizeBytes"].as_u64().unwrap();
        let exists = s["exists"].as_bool() == Some(true);
        let actual = if exists {
            s["actualBytes"].as_u64().unwrap_or(0)
        } else {
            0
        };
        // Unknown residual state cannot be treated as a clean file.
        let partial = s["hasPartFile"].as_bool().unwrap_or(exists);
        let state = if partial {
            "partial_residual"
        } else if !exists {
            "missing"
        } else if actual != expected {
            "size_mismatch"
        } else if f["sha256"].as_str().is_some_and(|hash| {
            !hash.eq_ignore_ascii_case(s["sha256"].as_str().unwrap_or_default())
        }) {
            "hash_mismatch"
        } else {
            "verified"
        };
        if state == "verified" {
            count += 1;
        } else if actual != expected || state == "hash_mismatch" {
            let prefix = if partial {
                s["partialBytes"]
                    .as_u64()
                    .filter(|v| *v < expected)
                    .unwrap_or(0)
            } else {
                0
            };
            missing += expected - prefix;
        }
        let path = format!("{}/{}", root, f["driveRelativePath"].as_str().unwrap());
        out.push(
            json!({"fileId":id,"filename":f["filename"],"drivePath":path,
            "expectedBytes":expected,"actualBytes":actual,"hasPartFile":partial,"status":state}),
        );
    }
    ensure!(by_id.is_empty(), "unexpected file in stat response");
    let total = out.len();
    let mut r = json!({"modelId":input["manifest"]["id"],"variantId":input["variant"]["id"],
        "passed":total>0 && count==total,"verifiedCount":count,"totalCount":total,"missingBytes":missing,
        "checkedAt":now(),"files":out});
    if count != total {
        r["blockReason"] = json!(format!(
            "{} 个文件未通过完整性校验，请补齐后重试。",
            total - count
        ));
    }
    Ok(r)
}

/// Validate immutable form metadata before handing anything to a remote engine.
pub(super) fn job_params(task: &Value, params: &Value, tier: &str) -> anyhow::Result<Value> {
    let provided = params.as_object().context("invalid params")?;
    let inputs = task["inputs"].as_array().unwrap();
    ensure!(
        provided
            .keys()
            .all(|k| k == "seed" || inputs.iter().any(|f| f["key"] == k.as_str())),
        "unknown input"
    );
    let mut all = json!({});
    for f in inputs {
        let k = f["key"].as_str().unwrap();
        let Some(v) = provided
            .get(k)
            .or_else(|| task["gpuPresets"][tier].get(k))
            .or_else(|| f.get("defaultValue"))
        else {
            ensure!(f["required"] != true, "missing input");
            continue;
        };
        match f["type"].as_str().unwrap() {
            "slider" | "number" => {
                let n = v.as_f64().context("not a number")?;
                ensure!(
                    f["min"].as_f64().is_none_or(|l| n >= l)
                        && f["max"].as_f64().is_none_or(|h| n <= h),
                    "outside allowed range"
                );
                if let Some(step) = f["step"].as_f64() {
                    let ratio = (n - f["min"].as_f64().unwrap_or(0.0)) / step;
                    ensure!(
                        step > 0.0 && (ratio - ratio.round()).abs() < 1e-7,
                        "not on step"
                    );
                }
            }
            "select" => ensure!(
                f["options"]
                    .as_array()
                    .is_some_and(|list| list.iter().any(|o| o["value"] == *v)),
                "invalid selection"
            ),
            "switch" => ensure!(v.is_boolean(), "invalid switch"),
            _ => ensure!(
                v.as_str()
                    .is_some_and(|s| f["required"] != true || !s.trim().is_empty()),
                "invalid field"
            ),
        }
        all[k] = v.clone();
    }
    if let Some(seed) = provided.get("seed") {
        all["seed"] = seed.clone();
    }
    if let Some(seed) = all.get("seed") {
        ensure!(seed.is_u64() || seed.is_i64(), "invalid seed");
    }
    if all.get("seed").is_none() || all["seed"] == -1 {
        all["seed"] = json!((Uuid::new_v4().as_u128() & 0x7fff_ffff) as u64);
    }
    Ok(all)
}
