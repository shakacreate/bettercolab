use super::*;
use std::{
    collections::{BTreeMap, HashSet},
    fmt::Write,
};

fn checkout(body: &mut String, repo: &str, commit: &str, dest: &str) -> Result<()> {
    let mut name = repo
        .strip_prefix("https://github.com/")
        .context("only HTTPS GitHub repositories are enabled")?
        .split('/');
    let owner = atom(name.next().context("missing repository owner")?)?;
    let project = atom(name.next().context("missing repository name")?)?;
    ensure!(
        name.next().is_none() && hex(commit, 40),
        "full repository commit required"
    );
    let pin = commit.to_ascii_lowercase();
    writeln!(
        body,
        r#"
(
  git init -q -- "{dest}"
  cd "{dest}"
  git -c http.followRedirects=false -c protocol.file.allow=never fetch -q --depth=1 --no-tags https://github.com/{owner}/{project} {pin}
  git -c advice.detachedHead=false checkout --detach {pin}
  test "$(git rev-parse --verify HEAD)" = "{pin}"
)"#
    )?;
    Ok(())
}
fn packages(body: &mut String, env: &Value) -> Result<()> {
    let mut groups = BTreeMap::<String, Vec<String>>::new();
    let mut seen = HashSet::new();
    for item in array(env, "pythonPackages")? {
        let req = item.as_str().context("bad requirement")?;
        let (name, ver) = req.split_once("==").context("unlocked package")?;
        atom(name)?;
        let normalized = name
            .split(['_', '-', '.'])
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("-")
            .to_ascii_lowercase();
        ensure!(
            seen.insert(normalized.clone())
                && !name.contains('+')
                && ver.as_bytes().first().is_some_and(u8::is_ascii_digit)
                && ver
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b".!_+-".contains(&c)),
            "invalid or duplicate package pin"
        );
        let mut index = String::from("https://pypi.org/simple");
        if let Some((_, cuda)) = ver.split_once("+cu") {
            if ["torch", "torchvision", "torchaudio"].contains(&normalized.as_str()) {
                ensure!(
                    !cuda.is_empty() && cuda.bytes().all(|b| b.is_ascii_digit()),
                    "invalid CUDA build"
                );
                index = format!("https://download.pytorch.org/whl/cu{cuda}");
            }
        }
        groups.entry(index).or_default().push(quote(req));
    }
    for (index, pins) in groups {
        writeln!(
            body,
            r#""$stage/venv/bin/pip" --isolated install --no-deps --only-binary=:all: --disable-pip-version-check --index-url={index} {}"#,
            pins.join(" ")
        )?;
    }
    writeln!(body, r#""$stage/venv/bin/pip" --isolated check"#)?;
    Ok(())
}
fn role(f: &Value) -> Result<&'static str> {
    Ok(match field(f, "role")? {
        "checkpoint" => "checkpoints",
        "diffusion_model" => "diffusion_models",
        "text_encoder" => "text_encoders",
        "vae" => "vae",
        "audio_codec" => "audio_encoders",
        "lora" => "loras",
        "config" => "configs",
        _ => bail!("invalid model role"),
    })
}

// Nothing in this script is executed by the Rust host. Python dependencies
// belong solely to the GPU inference engine's private environment on Colab.
const BEGIN: &str = r#"
unset PYTHONPATH PYTHONHOME
export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export PIP_CONFIG_FILE=/dev/null HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1
safe_parent /content/BetterColab
mkdir -p /content/BetterColab
cd /content/BetterColab
[[ ! -e active && ! -L active ]] || exit 75
stage=$(mktemp -d "$PWD/engine.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
# Keep package output on the VM, never in the SSH response or user logs.
exec >"$stage/install.log" 2>&1
"#;
const LAUNCH: &str = r#"
cd /content/BetterColab
safe_parent "$PWD/runs"
mkdir -p runs
run=$(mktemp -d "$PWD/runs/bcXXXXXXXX")
mkdir "$run/input" "$run/output" "$run/tmp"
export BC_OUTPUT="$run/output" BC_INPUT="$run/input" BC_RUN="$run"
export PATH="$stage/venv/bin:$PATH" VIRTUAL_ENV="$stage/venv"
cd "$stage/engine"
baseline=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | sed -n '1p')
total=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | sed -n '1p')
[[ "$baseline" =~ ^[0-9]+$ && "$total" =~ ^[0-9]+$ && "$total" -ge "$min_mib" ]]
# Reject a pre-existing server. A successful probe must later belong to this process.
if (echo >/dev/tcp/127.0.0.1/8188) 2>/dev/null; then exit 98; fi
if [[ "$engine" == comfyui ]]; then
  cmd=("$stage/venv/bin/python" -s main.py --listen 127.0.0.1 --port 8188 --disable-auto-launch --input-directory "$BC_INPUT" --output-directory "$BC_OUTPUT" --temp-directory "$run/tmp")
else
  # Custom/diffusers recipes provide the *pinned* loopback protocol adapter.
  test -x ./bettercolab-server
  cmd=(./bettercolab-server --listen 127.0.0.1 --port 8188 --output-directory "$BC_OUTPUT")
fi
nohup setsid "${cmd[@]}" >"$run/engine.log" 2>&1 </dev/null &
"#;
const BOOT: &str = r#"
pid=$!
cd /content/BetterColab
printf '%s\n%s\n%s\n%s\n' "$pid" "$baseline" "$run" "$stage" > "$run/control"
mv -T -- "$run/control" active
trap - EXIT
"#;

/// Compile a pinned installation plan. Does not fetch, execute or resolve
/// anything on the desktop or Android device. External branch names, ranges,
/// editor workflows, and plugin-provided unpinned requirements are not used.
pub fn build_install_script(model: &Value, variant: &Value, drive_root: &str) -> Result<String> {
    let root = drive(drive_root)?;
    let env = &model["pinnedEnv"];
    let engine = field(env, "engine")?;
    ensure!(
        matches!(engine, "comfyui" | "custom" | "diffusers"),
        "unsupported engine"
    );
    let mid = component(model, "id")?;
    let vid = component(variant, "id")?;
    let min = variant["minVramGb"]
        .as_f64()
        .context("minimum VRAM missing")?;
    ensure!((4.0..=4096.0).contains(&min), "bad minimum VRAM");
    let min_mib = (min * 1024.0).ceil() as u64;
    let mount = mount();
    let mut body=format!("{mount}\n{BEGIN}\nengine={engine}\nmin_mib={min_mib}\nexport BC_MODEL_ID={mid} BC_VARIANT_ID={vid}\n");
    checkout(
        &mut body,
        field(env, "repoUrl")?,
        field(env, "engineCommit")?,
        "$stage/engine",
    )?;
    let mut names = HashSet::new();
    if env.get("customNodes").is_some() {
        for node in array(env, "customNodes")? {
            let name = component(node, "name")?;
            ensure!(names.insert(name.to_lowercase()), "duplicate custom node");
            let dest = format!("$stage/engine/custom_nodes/{name}");
            writeln!(
                body,
                r#"safe_parent "$stage/engine/custom_nodes"
mkdir -p "$stage/engine/custom_nodes"
[[ ! -e "{dest}" && ! -L "{dest}" ]]"#
            )?;
            checkout(
                &mut body,
                field(node, "repoUrl")?,
                field(node, "commit")?,
                &dest,
            )?;
        }
    }
    writeln!(body, r#"python3 -I -m venv "$stage/venv""#)?;
    packages(&mut body, env)?;
    let mut links = HashSet::new();
    let mut paths = json!({});
    let entries = array(variant, "files")?;
    ensure!(!entries.is_empty(), "empty manifest");
    for file in entries {
        let id = field(file, "id")?;
        let name = component(file, "filename")?;
        let src = file_path(&root, file)?;
        let folder = role(file)?;
        ensure!(
            (engine != "comfyui" || links.insert((folder, name))) && paths.get(id).is_none(),
            "duplicate weight"
        );
        let len = file["sizeBytes"]
            .as_u64()
            .filter(|n| *n > 0)
            .context("invalid size")?;
        paths[id] = json!(src);
        writeln!(
            body,
            r#"src={}
safe_parent "$src"
[[ -f "$src" && "$(stat -c %s -- "$src")" == "{len}" ]]
for ext in .part .tmp .aria2; do
  [[ ! -e "$src$ext" && ! -L "$src$ext" ]]
done"#,
            quote(&src)
        )?;
        if let Some(sha) = file.get("sha256") {
            let hash = sha.as_str().context("invalid digest")?.to_ascii_lowercase();
            writeln!(
                body,
                r#"test "$(sha256sum < "$src" | cut -c 1-64)" = "{hash}""#
            )?;
        }
        if engine == "comfyui" {
            writeln!(
                body,
                r#"folder="$stage/engine/models/{folder}"
safe_parent "$folder"
mkdir -p "$folder"
ln -sT -- "$src" "$folder/{name}""#
            )?;
        }
    }
    writeln!(body, "export BC_WEIGHT_PATHS={}", quote(&paths.to_string()))?;
    body.push_str(LAUNCH);
    body.push_str(BOOT);
    Ok(script("deploy", &body))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn no_dependency_resolution_or_shell_injection() {
        let mut cmd = String::new();
        for pkg in [
            "torch",
            "torch>=2",
            "dep==1; echo x",
            "torch==2.*",
            "a[b]==2",
        ] {
            assert!(packages(&mut cmd, &json!({"pythonPackages":[pkg]})).is_err());
        }
        packages(
            &mut cmd,
            &json!({"pythonPackages":["torch==2.5.1+cu124","foo==1.2.3"]}),
        )
        .unwrap();
        assert!(
            cmd.contains("https://download.pytorch.org/whl/cu124") && cmd.contains("--no-deps")
        );
        assert!(checkout(&mut cmd, "https://github.com/example/model", "main", "dest").is_err());
        assert!(checkout(
            &mut cmd,
            "https://github.com/example/$(id)",
            &"b".repeat(40),
            "dest"
        )
        .is_err());
    }
}
