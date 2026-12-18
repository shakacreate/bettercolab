use super::*;
use std::{collections::HashSet, fmt::Write, time::Instant};
use url::Url;
const STAT: &str = r#"
size() {
  if [[ -L "$1" || ( -e "$1" && ! -f "$1" ) ]]; then
    if [[ "$2" == "tmp" ]]; then printf 0; else exit 73; fi
  elif [[ -f "$1" ]]; then stat -c %s -- "$1"
  else printf -- '-'
  fi
}
probe() {
  local n p t a h=-
  safe_parent "$(dirname -- "$1")"
  n=$(size "$1" final)
  p=$(size "$1.part" tmp)
  t=$(size "$1.tmp" tmp)
  a=$(size "$1.aria2" tmp)
  if [[ "$2" == 1 && "$n" == "$3" ]]; then
    h=$(sha256sum < "$1" | cut -c 1-64)
  fi
  printf '%s %s %s %s %s\n' "$n" "$p" "$t" "$a" "$h"
}
"#;
fn parse_size(s: &str) -> Result<Option<u64>> {
    if s == "-" {
        return Ok(None);
    }
    ensure!(
        !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()),
        "bad remote file length"
    );
    Ok(Some(s.parse()?))
}
fn size(file: &Value) -> Result<u64> {
    file["sizeBytes"]
        .as_u64()
        .filter(|n| *n > 0 && *n <= i64::MAX as u64)
        .context("invalid byte count")
}
fn stats_report(files: &[Value], raw: &str) -> Result<Value> {
    let mut rows = raw.lines();
    let mut out = Vec::with_capacity(files.len());
    for file in files {
        let row: Vec<_> = rows
            .next()
            .context("missing stat row")?
            .split_ascii_whitespace()
            .collect();
        ensure!(row.len() == 5, "invalid stat row");
        let final_len = parse_size(row[0])?;
        let sidecars = [
            parse_size(row[1])?,
            parse_size(row[2])?,
            parse_size(row[3])?,
        ];
        let mut stat = json!({
            "fileId":field(file,"id")?,"exists":final_len.is_some(),"actualBytes":final_len.unwrap_or(0),
            "hasPartFile":sidecars.iter().any(Option::is_some),
            "partialBytes":sidecars[0].unwrap_or(0)
        });
        if row[4] != "-" {
            ensure!(hex(row[4], 64), "invalid remote digest");
            stat["sha256"] = json!(row[4].to_ascii_lowercase());
        }
        out.push(stat);
    }
    ensure!(
        rows.next().is_none() && !out.is_empty(),
        "unexpected stat rows"
    );
    Ok(Value::Array(out))
}
pub(super) async fn stat(t: &dyn Transport, v: &Value, root: &str) -> Result<Value> {
    let files = array(v, "files")?;
    let mount = mount();
    let mut body = format!("{mount}\n{STAT}\n");
    for f in files {
        writeln!(
            body,
            "probe {} {} {}",
            quote(&file_path(root, f)?),
            u8::from(f.get("sha256").is_some()),
            size(f)?
        )?;
    }
    stats_report(files, &t.exec(&script("stat", &body)).await?)
}

pub(super) fn validate_source(f: &Value) -> Result<&str> {
    let url = field(f, "downloadUrl")?;
    let u = Url::parse(url)?;
    ensure!(
        u.scheme() == "https"
            && u.username().is_empty()
            && u.password().is_none()
            && u.port().is_none()
            && u.fragment().is_none()
            && u.query().is_none()
            && !url.chars().any(char::is_control)
            && !url.contains('\\'),
        "invalid weight URI"
    );
    let parts: Vec<_> = u
        .path_segments()
        .context("weight URL missing path")?
        .collect();
    match u.host_str() {
        Some("huggingface.co") => ensure!(
            parts.len() >= 5 && parts[2] == "resolve" && hex(parts[3], 40),
            "unlocked model revision"
        ),
        Some("github.com") => ensure!(
            parts.len() >= 6
                && parts[2] == "releases"
                && parts[3] == "download"
                && f.get("sha256").is_some(),
            "GitHub release weight must be hash locked"
        ),
        _ => bail!("weight host is not approved"),
    }
    Ok(url)
}

// The URL comes exclusively from a trusted immutable recipe, never from an
// HTTP parameter. The Drive FUSE mount is verified before touching any file.
// The preceding piece of a transfer stays on Drive; curl -C checks for HTTP
// range support and refuses to append a 200 response to a nonempty file.
const FETCH: &str = r#"
safe_parent "$(dirname -- "$dst")"
mkdir -p -- "$(dirname -- "$dst")"
safe_parent "$(dirname -- "$dst")"
part="$dst.part"
for p in "$dst" "$part" "$dst.aria2" "$dst.tmp"; do
  [[ ! -L "$p" && ( ! -e "$p" || -f "$p" ) ]] || exit 73
done
# Per-path lock on the runtime disk; Drive's FUSE may not support flock.
lock=$(printf '%s' "$dst" | sha256sum | cut -c 1-64)
exec 9>"/tmp/bettercolab-$lock.lock"
flock -n 9 || exit 75
valid() {
  [[ -f "$1" && "$(stat -c %s -- "$1")" == "$expected" ]] || return 1
  [[ -z "$digest" || "$(sha256sum < "$1" | cut -c 1-64)" == "$digest" ]]
}
if valid "$dst"; then
  # The payload already verifies. Retire just the stale sidecars.
  rm -f -- "$part" "$dst.aria2" "$dst.tmp"
else
  if ! valid "$part"; then
    if [[ -e "$part" && "$(stat -c %s -- "$part")" -ge "$expected" ]]; then
      : > "$part"
    fi
    fetch() {
      curl --disable --fail --silent --show-error --location --max-redirs 8 \
        --proto '=https' --proto-redir '=https' --connect-timeout 25 \
        --speed-time 120 --speed-limit 256 --globoff --max-filesize "$expected" \
        --continue-at - --output "$part" -- "$url"
    }
    if fetch; then :; else
      rc=$?
      if [[ $rc == 33 ]]; then : > "$part"; fetch; else exit "$rc"; fi
    fi
  fi
  valid "$part" || exit 65
  mountpoint -q /content/drive || exit 72
  # Both files share a parent, hence a same-mount rename, never a local copy.
  mv -fT -- "$part" "$dst"
  rm -f -- "$dst.aria2" "$dst.tmp"
fi
stat -c %s -- "$dst"
"#;
fn download_script(root: &str, f: &Value) -> Result<String> {
    let dest = file_path(root, f)?;
    let digest = f
        .get("sha256")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_ascii_lowercase();
    let mount = mount();
    let body = format!(
        "{mount}\ndst={}\nexpected={}\ndigest={}\nurl={}\n{FETCH}",
        quote(&dest),
        size(f)?,
        quote(&digest),
        quote(validate_source(f)?)
    );
    Ok(script("download", &body))
}
pub(super) async fn download(t: &dyn Transport, input: &Value, emit: &Emitter) -> Result<()> {
    let m = &input["manifest"];
    let v = &input["variant"];
    let files = array(input, "files")?;
    let root = drive(field(&input["config"], "driveModelsRoot")?)?;
    let declared = array(v, "files")?;
    let total = declared.iter().try_fold(0u64, |n, f| {
        n.checked_add(size(f)?).context("manifest size overflow")
    })?;
    let mut remaining = total;
    let mut ids = HashSet::new();
    let mut commands = vec![];
    for f in files {
        ensure!(
            declared.contains(f) && ids.insert(field(f, "id")?),
            "not a unique manifest file"
        );
        remaining = remaining
            .checked_sub(size(f)?)
            .context("invalid declared transfer size")?;
        commands.push(download_script(&root, f)?);
    }
    let mut complete = remaining;
    for (f, cmd) in files.iter().zip(commands) {
        let expected = size(f)?;
        let progress = |n: u64, speed: f64| {
            let n = n.min(expected);
            event(
                emit,
                "download.progress",
                json!({
                    "modelId":m["id"],"variantId":v["id"],"currentFile":f["filename"],
                    "filePercent":100.0*n as f64/expected as f64,
                    "overallPercent":100.0*(complete+n) as f64/total as f64,
                    "speedMbps":speed
                }),
            );
        };
        progress(0, 0.);
        let mut last = None;
        let mount = mount();
        let poll=script("progress",&format!("{mount}\nf={}\nsafe_parent \"$f\"\nif [[ -f \"$f\" ]]; then stat -c %s -- \"$f\"; fi",quote(&format!("{}.part",file_path(&root,f)?))));
        let transfer = t.exec(&cmd);
        tokio::pin!(transfer);
        let reply = loop {
            tokio::select! {
                biased;
                result=&mut transfer=>break result?,
                _=tokio::time::sleep(Duration::from_secs(2))=>{
                    if let Ok(Ok(s))=tokio::time::timeout(Duration::from_secs(3),t.exec(&poll)).await{
                        if let Ok(n)=s.trim().parse::<u64>(){
                            let speed=last.map_or(0.,|(then,prev):(Instant,u64)|8.*n.saturating_sub(prev) as f64/1e6/then.elapsed().as_secs_f64().max(0.001));
                            progress(n,speed);
                            last=Some((Instant::now(),n));
                        }
                    }
                }
            }
        };
        ensure!(
            reply.trim().parse::<u64>()? == expected,
            "remote download receipt byte mismatch"
        );
        progress(expected, 0.);
        complete += expected;
    }
    Ok(())
}

fn artifact(s: &str) -> Result<&str> {
    let mut path = s
        .strip_prefix("/content/BetterColab/runs/")
        .context("untrusted artifact root")?
        .split('/');
    atom(path.next().context("missing run")?)?;
    ensure!(
        path.next() == Some("output") && path.clone().next().is_some(),
        "artifact outside output"
    );
    for p in path {
        atom(p)?;
    }
    Ok(s)
}
pub(super) async fn pull(t: &dyn Transport, input: &Value) -> Result<()> {
    let src = artifact(field(input, "remotePath")?)?;
    let local = Path::new(field(input, "localPath")?);
    ensure!(local.is_absolute(), "receiver path must be absolute");
    let cmd = script(
        "artifact",
        &format!(
            "{}\nf={}\nsafe_parent \"$f\"\ntest -f \"$f\"; stat -c %s -- \"$f\"",
            SAFE_PARENT,
            quote(src)
        ),
    );
    let expected = t.exec(&cmd).await?.trim().parse::<u64>()?;
    ensure!(expected > 0, "empty engine artifact");
    let received = t.get(src, local).await?;
    ensure!(
        received == expected && tokio::fs::metadata(local).await?.len() == expected,
        "truncated SFTP output"
    );
    Ok(())
}
pub(super) async fn backup(t: &dyn Transport, input: &Value) -> Result<()> {
    let src = artifact(field(input, "remotePath")?)?;
    let dest = drive(field(input, "drivePath")?)?;
    let prefix = format!(
        "{DRIVE}/BetterColab/outputs/{}/",
        component(&input["manifest"], "id")?
    );
    atom(
        dest.strip_prefix(&prefix)
            .context("invalid backup folder")?,
    )?;
    let mount = mount();
    let body = format!(
        "{mount}\nsrc={}\ndst={}\n{}",
        quote(src),
        quote(&dest),
        r#"
safe_parent "$src"; safe_parent "$dst"
test -f "$src"; test ! -e "$dst"
mkdir -p -- "$(dirname -- "$dst")"
temp=$(mktemp "$dst.XXXXXXXX.part")
trap 'rm -f -- "$temp"' EXIT
cp -- "$src" "$temp"
n=$(stat -c %s -- "$src")
[[ "$n" -gt 0 && "$n" == "$(stat -c %s -- "$temp")" ]]
mv -nT -- "$temp" "$dst"
[[ ! -e "$temp" && -f "$dst" && "$n" == "$(stat -c %s -- "$dst")" ]]
printf '%s\n' "$n"
"#
    );
    ensure!(
        t.exec(&script("backup", &body))
            .await?
            .trim()
            .parse::<u64>()?
            > 0,
        "Drive backup incomplete"
    );
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn strict_scan_and_file_containment() {
        let files = vec![json!({"id":"w"})];
        for r in ["", "2 - - -", "3 - - - -\n1 - - - -", "2 0 - - bad"] {
            assert!(stats_report(&files, r).is_err());
        }
        assert_eq!(
            stats_report(&files, "2 - 0 - -\n").unwrap()[0]["hasPartFile"],
            true
        );
        assert_eq!(
            stats_report(&files, "- 492 - - -\n").unwrap()[0]["partialBytes"],
            492
        );
        assert!(drive("MyDrive/../x").is_err());
        assert!(artifact("/content/BetterColab/runs/abc/output/../foo.png").is_err());
    }
    #[test]
    fn cannot_deploy_untrusted_download_source() {
        let mut f = json!({"filename":"f","sizeBytes":32,"driveRelativePath":"a/b/f"});
        for link in [
            "https://localhost/private",
            "http://huggingface.co/a/b/resolve/main/c",
            "https://huggingface.co/a/b/resolve/main/c",
        ] {
            f["downloadUrl"] = json!(link);
            assert!(download_script(DRIVE, &f).is_err())
        }
        f["downloadUrl"] = json!(format!(
            "https://huggingface.co/a/b/resolve/{}/w",
            "a".repeat(40)
        ));
        let cmd = download_script(DRIVE, &f).unwrap();
        assert!(cmd.contains("--continue-at -") && cmd.contains("valid \"$part\" || exit 65"));
        assert!(cmd.contains("mv -fT -- \"$part\" \"$dst\""));
    }
}

pub(super) async fn uninstall(t: &dyn Transport, input: &Value) -> Result<Value> {
    let root = drive(field(&input["config"], "driveModelsRoot")?)?;
    ensure!(root != DRIVE, "MyDrive itself is not a weight root");
    let backup = format!("{DRIVE}/BetterColab/outputs");
    let rp = Path::new(&root);
    let op = Path::new(&backup);
    ensure!(
        !rp.starts_with(op) && !op.starts_with(rp),
        "overlapping output backup"
    );
    let local_out = Path::new(field(&input["config"], "localOutputDir")?);
    ensure!(
        !rp.starts_with(local_out) && !local_out.starts_with(rp),
        "overlapping output directory"
    );
    let model = component(&input["manifest"], "id")?;
    let variant = component(&input["variant"], "id")?;
    let prefix = format!("{model}/{variant}/");
    let only = input["cleanResidualsOnly"].as_bool().unwrap_or(false);
    let mut names = vec![];
    for f in array(&input["variant"], "files")? {
        file_path(&root, f)?;
        let rel = field(f, "driveRelativePath")?;
        ensure!(rel.starts_with(&prefix), "outside selected variant");
        for suffix in crate::managed_files::SUFFIXES {
            if only && suffix.is_empty() {
                continue;
            }
            names.push(format!("{rel}{suffix}"));
        }
    }
    let py = include_str!("cleanup_remote.py");
    let cmd = script(
        "uninstall",
        &format!(
            "{}\npython3 - {} {} <<'__BC_CLEANUP_PY__'\n{py}\n__BC_CLEANUP_PY__",
            mount(),
            quote(&root),
            quote(&serde_json::to_string(&names)?)
        ),
    );
    let counts: Value = serde_json::from_str(t.exec(&cmd).await?.trim())?;
    ensure!(
        counts["deletedFiles"]
            .as_u64()
            .is_some_and(|n| n <= names.len() as u64)
            && counts["freedBytes"].is_u64(),
        "invalid cleanup receipt"
    );
    Ok(counts)
}

pub(super) async fn mirror(t: &dyn Transport, input: &Value) -> Result<()> {
    use crate::managed_files::{selection, Dir};
    let root = drive(field(&input["config"], "driveModelsRoot")?)?;
    for ((parent, name), f) in selection(input)?
        .into_iter()
        .zip(array(&input["variant"], "files")?)
    {
        let dir =
            std::sync::Arc::new(Dir::open(&parent, true)?.context("local mirror unavailable")?);
        let size = size(f)?;
        let sha = f["sha256"].as_str().map(ToOwned::to_owned);
        let matches = |name: &str| {
            let d = dir.clone();
            let sha = sha.clone();
            let name = name.to_owned();
            async move {
                tokio::task::spawn_blocking(move || -> Result<bool> {
                    Ok(d.regular(&name)? == Some(size)
                        && match sha {
                            Some(expected) => expected.eq_ignore_ascii_case(&d.digest(&name)?),
                            None => true,
                        })
                })
                .await?
            }
        };
        let part = format!("{name}.part");
        if matches(&name).await? {
            // A complete installed file supersedes app-owned transfer leftovers.
            for suffix in &crate::managed_files::SUFFIXES[1..] {
                let tmp = format!("{name}{suffix}");
                if dir.regular(&tmp)?.is_some() {
                    std::fs::remove_file(dir.path.join(tmp))?;
                }
            }
            continue;
        }
        if !matches(&part).await? {
            if dir.regular(&part)?.is_some() {
                std::fs::remove_file(dir.path.join(&part))?;
            }
            let copied = t.get(&file_path(&root, f)?, &dir.path.join(&part)).await?;
            ensure!(
                copied == size && matches(&part).await?,
                "local mirror byte/hash mismatch"
            );
        }
        dir.regular(&name)?; // reject junctions/symlinks before publication
        std::fs::rename(dir.path.join(&part), dir.path.join(&name))?;
        for suffix in [".tmp", ".aria2"] {
            let tmp = format!("{name}{suffix}");
            if dir.regular(&tmp)?.is_some() {
                std::fs::remove_file(dir.path.join(tmp))?;
            }
        }
    }
    Ok(())
}
