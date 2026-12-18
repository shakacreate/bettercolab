//! Pure Rust orchestration. Shell fragments in this module are sent as *data* to
//! a Colab runtime over a private SSH channel. They are never run by the host.
mod engine;
mod graph;
mod install;
mod storage;

use crate::{service::Emitter, transport::Transport};
use anyhow::{bail, ensure, Context, Result};
pub use install::build_install_script;
use serde_json::{json, Value};
use std::{path::Path, time::Duration};

const ROOT: &str = "/content/BetterColab";
const DRIVE: &str = "/content/drive/MyDrive";
const ENGINE_PORT: u16 = 8188;
const SAFE_PARENT: &str = r#"
safe_parent() {
  local p="$1"
  while [[ "$p" != / ]]; do
    [[ ! -L "$p" ]] || exit 73
    p=$(dirname -- "$p")
  done
}
"#;

fn mount() -> String {
    format!(
        "mountpoint -q /content/drive && test -d /content/drive/MyDrive || exit 72\n{SAFE_PARENT}"
    )
}
fn field<'a>(val: &'a Value, key: &str) -> Result<&'a str> {
    val.get(key)
        .and_then(Value::as_str)
        .with_context(|| format!("missing string: {key}"))
}
fn array<'a>(val: &'a Value, key: &str) -> Result<&'a [Value]> {
    val.get(key)
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .with_context(|| format!("missing array: {key}"))
}
pub(crate) fn atom(s: &str) -> Result<&str> {
    let head=s.split('.').next().unwrap_or("").to_ascii_uppercase();
    let numbered=|prefix:&str| head.strip_prefix(prefix).is_some_and(|s| s.len()==1 && matches!(s.as_bytes()[0],b'1'..=b'9'));
    ensure!(!matches!(head.as_str(),"CON"|"PRN"|"AUX"|"NUL") && !numbered("COM") && !numbered("LPT"),"reserved file name");
    ensure!(
        !s.is_empty()
            && s.len() <= 240
            && !s.ends_with('.')
            && s.as_bytes()[0].is_ascii_alphanumeric()
            && s.bytes()
                .all(|x| x.is_ascii_alphanumeric() || b"-+._".contains(&x)),
        "invalid path component"
    );
    Ok(s)
}
fn component<'a>(val: &'a Value, key: &str) -> Result<&'a str> {
    atom(field(val, key)?)
}
fn quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}
fn hex(s: &str, n: usize) -> bool {
    s.len() == n && s.bytes().all(|c| c.is_ascii_hexdigit())
}
fn drive(s: &str) -> Result<String> {
    let rel = s.strip_prefix("/content/drive/").unwrap_or(s);
    ensure!(
        rel == "MyDrive" || rel.starts_with("MyDrive/"),
        "expected MyDrive path"
    );
    ensure!(
        rel.split('/').all(|p| !p.is_empty()
            && p != "."
            && p != ".."
            && !p.contains('\\')
            && !p.chars().any(char::is_control)),
        "invalid Drive path"
    );
    Ok(format!("/content/drive/{rel}"))
}
fn file_path(root: &str, file: &Value) -> Result<String> {
    let rel = field(file, "driveRelativePath")?;
    for p in rel.split('/') {
        atom(p)?;
    }
    let filename = field(file, "filename")?;
    ensure!(
        Some(filename) == rel.rsplit('/').next()
            && ![".part", ".tmp", ".aria2"]
                .iter()
                .any(|x| filename.ends_with(x)),
        "invalid weight filename"
    );
    if let Some(v) = file.get("sha256") {
        ensure!(hex(v.as_str().unwrap_or_default(), 64), "invalid SHA-256");
    }
    Ok(format!("{root}/{rel}"))
}
fn script(op: &str, body: &str) -> String {
    format!("# bettercolab:{op}\nbash -s <<'__BETTERCOLAB_SCRIPT__'\nset -euo pipefail\numask 077\n{body}\n__BETTERCOLAB_SCRIPT__\n")
}
fn event(emit: &Emitter, kind: &str, payload: Value) {
    emit(json!({"type":kind,"timestamp":chrono::Utc::now().to_rfc3339(),"payload":payload}));
}

/// Validate all sources and pins before interrupting an already-running engine.
pub fn validate_recipe(model: &Value, variant: &Value, root: &str) -> Result<()> {
    build_install_script(model, variant, root)?;
    for file in array(variant, "files")? {
        storage::validate_source(file)?;
    }
    Ok(())
}
/// Called from the serialized service, with validated manifest data, never
/// with a free-form command from an HTTP caller. A failed stat is not a pass.
pub async fn run(
    transport: &dyn Transport,
    op: &str,
    input: &Value,
    emit: Emitter,
) -> Result<Value> {
    let m = &input["manifest"];
    let v = &input["variant"];
    match op {
        "preflight" => {
            if m["id"] == "cosyvoice-2" && m["recipeStatus"] == "template_needs_pin" {
                ensure!(array(v, "files")?.iter().any(|f| f["filename"] == "spk2info.pt"),
                    "CosyVoice2 zero-shot bundle needs a reviewed local adapter and full dependency lock");
            }
            validate_recipe(m, v, field(&input["config"], "driveModelsRoot")?)?;
            if m["pinnedEnv"]["engine"] == "comfyui" {
                graph::workflows(input).await?;
            }
            Ok(Value::Null)
        }
        "stat" => {
            storage::stat(
                transport,
                v,
                &drive(field(&input["config"], "driveModelsRoot")?)?,
            )
            .await
        }
        "uninstall" => storage::uninstall(transport, input).await,
        "mirror" => {
            storage::mirror(transport,input).await?;
            Ok(Value::Null)
        }
        "download" => {
            storage::download(transport, input, &emit).await?;
            Ok(Value::Null)
        }
        "deploy" => {
            let root = field(&input["config"], "driveModelsRoot")?;
            let script = build_install_script(m, v, root)?;
            if m["pinnedEnv"]["engine"] == "comfyui" {
                graph::workflows(input).await?;
            }
            transport.exec(&script).await?;
            Ok(Value::Null)
        }
        "tunnel" => engine::ready(transport, input).await,
        "unload" => {
            engine::unload(transport).await?;
            Ok(Value::Null)
        }
        "generate" => engine::generate(transport, input, emit).await,
        "cancel" => {
            engine::cancel(transport, input).await?;
            Ok(Value::Null)
        }
        "pull" => {
            storage::pull(transport, input).await?;
            Ok(Value::Null)
        }
        "backup" => {
            storage::backup(transport, input).await?;
            Ok(Value::Null)
        }
        _ => bail!("unknown deployment operation: {op}"),
    }
}
