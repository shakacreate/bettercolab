//! RUST_CORE_SPEC §4. No OAuth credentials, external networking, Google account,
//! Drive mount, NDK or GPU is needed to run these twelve offline tests.
//! See support/mod.rs for the precise mock boundary.
mod support;

use bettercolab_core::{deploy::build_install_script, service::Service, start_loopback_server};
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    fs,
    path::Path,
    sync::{atomic::Ordering, Arc},
    time::Duration,
};
use support::*;
use tokio::time::{advance, timeout};
use tokio_tungstenite::{connect_async, tungstenite::Message};

fn audit_tree(path: &Path, check_sources: bool) {
    for item in fs::read_dir(path).unwrap() {
        let item = item.unwrap();
        let name = item.file_name();
        if name == "target" || name == ".git" {
            continue;
        }
        let p = item.path();
        assert!(
            !p.extension()
                .is_some_and(|e| e.eq_ignore_ascii_case("ipynb")),
            "{}",
            p.display()
        );
        if item.file_type().unwrap().is_dir() {
            audit_tree(&p, check_sources || name == "src" || name == "examples");
        } else if check_sources && p.extension().is_some_and(|e| e == "rs") {
            let src = fs::read_to_string(&p).unwrap();
            let code: String = src
                .lines()
                .filter(|line| !line.trim_start().starts_with("//"))
                .flat_map(str::chars)
                .filter(|ch| !ch.is_whitespace())
                .collect();
            for forbidden in [
                ".ipynb",
                "gradio.live",
                "trycloudflare.com",
                "0.0.0.0:",
                "[::]:",
                "Command::new(\"ssh",
                "Command::new(\"python",
            ] {
                assert!(!code.contains(forbidden), "{forbidden} in {}", p.display());
            }
        }
    }
}

#[tokio::test]
async fn test_no_ipynb_generation() {
    let dir = tempfile::tempdir().unwrap();
    let h = start_loopback_server(0, dir.path().to_owned(), CATALOG)
        .await
        .unwrap();
    let port = h.port();
    assert_eq!(h.local_addr().ip(), std::net::Ipv4Addr::LOCALHOST);
    assert_ne!(port, 0);
    let base = format!("http://127.0.0.1:{port}/api/v1");
    let http = client();
    let doc: Value = serde_json::from_str(CATALOG).unwrap();
    let manifest: Value = serde_json::from_str(MANIFEST).unwrap();
    for (path, ops) in openapi()["paths"].as_object().unwrap() {
        if ops.get("get").is_none() {
            continue;
        }
        let r = http
            .get(format!("http://127.0.0.1:{port}{path}"))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 200, "{path}");
        let result = assert_response(path, "GET", 200, &r.bytes().await.unwrap());
        if path == "/api/v1/models" {
            let models = result["models"].as_array().unwrap();
            assert_eq!(models.len(), doc["models"].as_array().unwrap().len());
            for item in models {
                validate(&manifest, &item["manifest"]);
                assert!(doc["models"]
                    .as_array()
                    .unwrap()
                    .contains(&item["manifest"]));
            }
        }
    }
    for (header, value) in [
        ("Origin", "https://not-the-app.example"),
        ("Host", "not-localhost.example"),
    ] {
        let resp = http
            .get(format!("{base}/health"))
            .header(header, value)
            .send()
            .await
            .unwrap();
        assert!(resp.status().is_client_error());
    }
    let invalid = http
        .patch(format!("{base}/config"))
        .json(&json!({"driveBackup":true}))
        .send()
        .await
        .unwrap();
    assert!(invalid.status().is_client_error());
    let socket = tokio::net::TcpStream::connect(("127.0.0.1", port))
        .await
        .unwrap();
    assert_eq!(
        socket.peer_addr().unwrap().ip(),
        std::net::Ipv4Addr::LOCALHOST
    );
    drop(socket);
    drop(http);
    h.shutdown().await.unwrap();
    assert!(tokio::net::TcpStream::connect(("127.0.0.1", port))
        .await
        .is_err());
    audit_tree(Path::new(env!("CARGO_MANIFEST_DIR")), false);
    audit_tree(dir.path(), false);
}

#[test]
fn test_recipe_pins_commits() {
    let data = fixture();
    let m = &data["models"][0];
    let render =
        |m: &Value| build_install_script(m, &m["variants"][0], "MyDrive/BetterColab/models");
    let script = render(m).unwrap();
    for pin in [ENGINE, NODE] {
        assert!(script.contains(pin), "absent pin {pin}");
    }
    assert!(script.contains("checkout"));
    assert!(!script.contains("git clone"));
    for p in m["pinnedEnv"]["pythonPackages"].as_array().unwrap() {
        assert!(script.contains(p.as_str().unwrap()));
    }
    for (pointer, bad) in [
        ("/pinnedEnv/engineCommit", "main"),
        ("/pinnedEnv/customNodes/0/commit", "latest"),
        ("/pinnedEnv/pythonPackages/0", "torch"),
        ("/pinnedEnv/pythonPackages/0", "torch>=2.5"),
        ("/pinnedEnv/pythonPackages/0", "torch==2.*"),
    ] {
        let mut broken = m.clone();
        *broken.pointer_mut(pointer).unwrap() = json!(bad);
        assert!(render(&broken).is_err(), "accepted {bad}");
    }
    // GPU attestation is distinct from structurally valid, source-verified pins.
    // A moving branch always fails, regardless of a status label.
    for status in ["template_needs_pin", "verified_for_gpu"] {
        let mut unpinned = m.clone();
        unpinned["pinnedEnv"]["engineCommit"] = json!("main");
        unpinned["recipeStatus"] = json!(status);
        assert!(render(&unpinned).is_err());
    }
}

#[tokio::test]
async fn test_verify_passes_exact_bytes() {
    let app = App::new().await;
    let report = app
        .req("POST", "/models/minimax-h3/verify", variant(), 200)
        .await;
    assert_eq!(report["passed"], true);
    assert_eq!(report["verifiedCount"], 2);
    assert_eq!(report["totalCount"], 2);
    assert_eq!(report["missingBytes"], 0);
    for f in report["files"].as_array().unwrap() {
        assert_eq!(f["actualBytes"], f["expectedBytes"]);
        assert_eq!(f["status"], "verified");
        assert!(!f["hasPartFile"].as_bool().unwrap());
    }
    app.deploy(MODEL_A).await;
    assert_eq!(app.get("/colab/status").await["activeModelId"], MODEL_A);
    assert!(app.cloud.count("stat") >= 2, "deploy must re-check Drive");
}

#[tokio::test]
async fn test_verify_blocks_missing_file() {
    let app = App::new().await;
    app.cloud.alpha("- - - - -");
    app.block(MODEL_A, "missing").await;
    assert_eq!(app.cloud.count("deploy") + app.cloud.count("unload"), 0);
    let last = app.get("/deploy/status").await;
    assert_eq!(last["overallStatus"], "blocked");
}

#[tokio::test]
async fn test_verify_blocks_one_byte_short() {
    let app = App::new().await;
    app.cloud.alpha("11 - - - -");
    app.block(MODEL_A, "size_mismatch").await;
    app.cloud.alpha("13 - - - -");
    app.block(MODEL_A, "size_mismatch").await;
    assert_eq!(app.cloud.count("deploy"), 0);
    // Same number of bytes is not enough when the optional digest is present.
    let mut catalog = fixture();
    catalog["models"][0]["variants"][0]["files"][0]["sha256"] = json!("a".repeat(64));
    let hashed = App::with(catalog).await;
    hashed.cloud.alpha(&format!("12 - - - {}", "b".repeat(64)));
    hashed.block(MODEL_A, "hash_mismatch").await;
    hashed.cloud.alpha(&format!("12 - - - {}", "a".repeat(64)));
    let report = hashed
        .req("POST", "/models/minimax-h3/verify", variant(), 200)
        .await;
    assert_eq!(report["passed"], true);
}

#[tokio::test]
async fn test_verify_blocks_part_residual() {
    let app = App::new().await;
    for stat in ["12 0 - - -", "12 - 0 - -", "12 - - 9 -"] {
        app.cloud.alpha(stat);
        app.block(MODEL_A, "partial_residual").await;
    }
    assert_eq!(app.cloud.count("deploy") + app.cloud.count("unload"), 0);
}

#[tokio::test]
async fn test_resume_only_downloads_missing() {
    let app = App::new().await;
    for row in ["- - - - -", "- 7 - - -", "11 - - - -"] {
        app.cloud.alpha(row);
        assert_eq!(
            app.req("POST", "/models/minimax-h3/verify", variant(), 200)
                .await["passed"],
            false
        );
        let before = app.cloud.ops().len();
        app.req("POST", "/models/minimax-h3/resume-missing", variant(), 202)
            .await;
        app.await_download().await;
        let ops = app.cloud.ops();
        let slice = &ops[before..];
        let i = slice.iter().position(|op| op == "download").unwrap();
        assert!(
            slice[..i].iter().any(|op| op == "stat"),
            "no preflight: {slice:?}"
        );
        assert!(
            slice[i + 1..].iter().any(|op| op == "stat"),
            "no post-transfer verification: {slice:?}"
        );
        let inputs = app.cloud.inputs("download");
        let files = inputs.last().unwrap()["files"].as_array().unwrap();
        assert_eq!(files.len(), 1);
        assert_eq!(files[0]["id"], "alpha");
    }
    let commands = app.cloud.commands.lock().unwrap();
    let transfers: Vec<_> = commands
        .iter()
        .filter(|c| c.starts_with("# bettercolab:download"))
        .collect();
    assert_eq!(transfers.len(), 3);
    for script in transfers {
        assert!(!script.contains("beta.safetensors"));
        assert!(script.contains("alpha.safetensors") && script.contains("--continue-at -"));
        let check = script.find("valid \"$part\" || exit").unwrap();
        let commit = script.find("mv -fT -- \"$part\" \"$dst\"").unwrap();
        assert!(check < commit);
    }
}

#[tokio::test(start_paused = true)]
async fn test_idle_watchdog_releases_instance() {
    let dir = tempfile::tempdir().unwrap();
    let cloud = Arc::new(Cloud::exact());
    let service = Service::with_backend(dir.path().to_owned(), CATALOG, cloud.clone())
        .await
        .unwrap();
    let get = || service.call("GET /api/v1/colab/status", None, Value::Null);
    let connect = || service.call("POST /api/v1/colab/connect", None, json!({"gpuTier":"L4"}));
    let mut tx = service.subscribe();
    assert_eq!(connect().await.unwrap().1["idleRemainingSeconds"], 1800);
    advance(Duration::from_secs(2)).await;
    tokio::task::yield_now().await;
    let mut telemetry = vec![];
    while let Ok(v) = tx.try_recv() {
        if v["type"] == "telemetry.tick" {
            telemetry.push(v);
        }
    }
    assert_eq!(telemetry.len(), 1);
    assert_eq!(telemetry[0]["payload"]["idleRemainingSeconds"], 1798);
    advance(Duration::from_secs(1796)).await;
    tokio::task::yield_now().await;
    assert_eq!(get().await.unwrap().1["idleRemainingSeconds"], 2);
    service.call("heartbeat", None, Value::Null).await.unwrap();
    advance(Duration::from_secs(2)).await;
    tokio::task::yield_now().await;
    assert_eq!(cloud.count("disconnect"), 0);
    assert_eq!(get().await.unwrap().1["idleRemainingSeconds"], 1798);
    advance(Duration::from_secs(1798)).await;
    tokio::task::yield_now().await;
    assert_eq!(cloud.count("disconnect"), 1);
    assert_eq!(get().await.unwrap().1["state"], "disconnected");
    advance(Duration::from_secs(60)).await;
    tokio::task::yield_now().await;
    assert_eq!(cloud.count("disconnect"), 1, "must not repeat releases");
    service
        .call(
            "PATCH /api/v1/config",
            None,
            json!({"idleTimeoutMinutes":1}),
        )
        .await
        .unwrap();
    assert_eq!(connect().await.unwrap().1["idleRemainingSeconds"], 60);
    advance(Duration::from_secs(62)).await;
    tokio::task::yield_now().await;
    assert_eq!(cloud.count("disconnect"), 2);
}

#[tokio::test]
async fn test_model_switch_unloads_vram_first() {
    let app = App::new().await;
    app.deploy(MODEL_A).await;
    app.cloud.alpha("- - - - -");
    app.req("POST", "/models/other-2.1/switch", variant(), 409)
        .await;
    assert_eq!(app.get("/colab/status").await["activeModelId"], MODEL_A);
    assert_eq!(app.cloud.count("unload"), 0);
    app.cloud.alpha("12 - - - -");
    let offset = app.cloud.ops().len();
    app.req("POST", "/models/other-2.1/switch", variant(), 200)
        .await;
    let ops = app.cloud.ops();
    let segment: Vec<_> = ops[offset..]
        .iter()
        .map(|s| s.as_str())
        .filter(|s| matches!(*s, "stat" | "unload" | "deploy" | "tunnel"))
        .collect();
    let stat = segment.iter().position(|s| *s == "stat").unwrap();
    let unload = segment.iter().position(|s| *s == "unload").unwrap();
    let load = segment.iter().position(|s| *s == "deploy").unwrap();
    let tunnel = segment.iter().position(|s| *s == "tunnel").unwrap();
    assert!(
        stat < unload && unload < load && load < tunnel,
        "{segment:?}"
    );
    assert_eq!(
        app.cloud.inputs("deploy").last().unwrap()["manifest"]["id"],
        MODEL_B
    );
    assert_eq!(app.get("/colab/status").await["activeModelId"], MODEL_B);
}

#[tokio::test]
async fn test_job_downloads_to_local_dir() {
    let app = App::new().await;
    let dir = app.outputs(false).await;
    app.deploy(MODEL_A).await;
    let first = app.generation(job(MODEL_A), "completed").await;
    let second = app.generation(job(MODEL_A), "completed").await;
    assert_ne!(first["localOutputPath"], second["localOutputPath"]);
    for j in [first, second] {
        let path = Path::new(j["localOutputPath"].as_str().unwrap());
        assert!(path.starts_with(&dir), "{path:?}");
        assert_eq!(fs::read(path).unwrap(), ARTIFACT);
        let name = path.file_name().unwrap().to_str().unwrap();
        assert!(
            name.contains(MODEL_A) && name.contains("42") && name.ends_with(".mp4"),
            "{name}"
        );
        let meta = dir
            .join("bettercolab_meta")
            .join(format!("{}.json", j["id"].as_str().unwrap()));
        let doc: Value = serde_json::from_slice(&fs::read(meta).unwrap()).unwrap();
        assert_eq!(doc["params"]["seed"], 42);
        assert_eq!(doc["localPath"], j["localOutputPath"]);
        assert_eq!(doc["driveBackedUp"], false);
    }
    assert_eq!(
        app.get("/gallery").await["items"].as_array().unwrap().len(),
        2
    );
    assert_eq!(app.cloud.fetched.lock().unwrap().len(), 2);
    assert_eq!(app.cloud.count("backup"), 0);
}

#[tokio::test]
async fn test_job_optional_drive_backup() {
    let app = App::new().await;
    app.outputs(true).await;
    app.deploy(MODEL_A).await;
    let saved = app.generation(job(MODEL_A), "completed").await;
    let backup = saved["driveBackupPath"].as_str().unwrap();
    assert!(backup.contains("MyDrive/BetterColab/outputs/minimax-h3/"));
    assert_eq!(app.cloud.inputs("backup")[0]["drivePath"], backup);
    assert_eq!(app.get("/gallery").await["items"][0]["driveBackedUp"], true);
    for (default, per_job) in [(true, false), (false, true)] {
        app.outputs(default).await;
        let mut j = job(MODEL_A);
        j["backupToDrive"] = json!(per_job);
        let local = app.generation(j, "completed").await;
        assert!(local.get("driveBackupPath").is_none());
        assert_eq!(
            fs::read(local["localOutputPath"].as_str().unwrap()).unwrap(),
            ARTIFACT
        );
    }
    assert_eq!(app.cloud.count("backup"), 1);
    assert_eq!(app.cloud.fetched.lock().unwrap().len(), 3);
}

#[tokio::test]
async fn test_ws_events_match_schema() {
    let app = App::new().await;
    let ws = format!("{}/ws/events", app.base.replace("http://", "ws://"));
    let (mut socket, handshake) = connect_async(ws).await.unwrap();
    assert_eq!(handshake.status(), 101);
    socket
        .send(Message::Text("heartbeat".into()))
        .await
        .unwrap();
    app.cloud.alpha("- - - - -");
    app.req("POST", "/models/minimax-h3/download", variant(), 202)
        .await;
    app.await_download().await;
    app.deploy(MODEL_A).await;
    app.req("POST", "/models/other-2.1/switch", variant(), 200)
        .await;
    app.generation(job(MODEL_B), "completed").await;
    app.cloud.fail_next.store(true, Ordering::SeqCst);
    app.generation(job(MODEL_B), "failed").await;
    app.req(
        "POST",
        "/models/minimax-h3/uninstall",
        json!({"variantId":VARIANT,"scope":"local","cleanResidualsOnly":true}),
        200,
    )
    .await;
    let schema: Value = serde_json::from_str(EVENTS).unwrap();
    let expected = event_types(&schema);
    let validator = jsonschema::options()
        .should_validate_formats(true)
        .build(&schema)
        .unwrap();
    let mut seen = HashSet::new();
    let done = timeout(Duration::from_secs(7), async {
        while let Some(frame) = socket.next().await {
            match frame.unwrap() {
                Message::Text(payload) => {
                    let event: Value = serde_json::from_str(&payload).unwrap();
                    if let Err(e) = validator.validate(&event) {
                        panic!("{e}: {event}")
                    }
                    assert_eq!(event.as_object().unwrap().len(), 3);
                    assert!(
                        !payload.contains("fixture generation failed"),
                        "raw backend errors must not leak"
                    );
                    seen.insert(event["type"].as_str().unwrap().to_owned());
                    if seen == expected {
                        break;
                    }
                }
                Message::Ping(_) | Message::Pong(_) => (),
                other => panic!("unexpected WebSocket frame {other:?}"),
            }
        }
    })
    .await;
    assert!(
        done.is_ok(),
        "missing event types: {:?}",
        expected.difference(&seen).collect::<Vec<_>>()
    );
    assert_eq!(seen, expected);
    socket.close(None).await.unwrap();
    // Cover the remaining REST operations through the same authenticated server.
    app.cloud.holding.store(true, Ordering::SeqCst);
    let j = app.req("POST", "/jobs", job(MODEL_B), 202).await;
    let id = j["id"].as_str().unwrap();
    app.wait_for("/jobs", |v| {
        v["jobs"]
            .as_array()
            .unwrap()
            .iter()
            .any(|j| j["id"] == id && j["status"] == "running")
    })
    .await;
    app.req("POST", &format!("/jobs/{id}/cancel"), Value::Null, 200)
        .await;
    app.cloud.gate.notify_waiters();
    app.wait_for("/jobs", |v| {
        v["jobs"]
            .as_array()
            .unwrap()
            .iter()
            .any(|j| j["id"] == id && j["status"] == "cancelled")
    })
    .await;
    app.req("POST", "/colab/disconnect", Value::Null, 200).await;
    app.req("POST", "/auth/logout", Value::Null, 200).await;
}

#[tokio::test]
async fn model_cleanup_all_scopes_and_runtime_block() {
    let app = App::new().await;
    let rel = app.state.path().join("models").join(MODEL_A).join(VARIANT);
    fs::create_dir_all(&rel).unwrap();
    let art = app.outputs(true).await;
    fs::create_dir_all(&art).unwrap();
    fs::write(art.join("work.png"), b"art").unwrap();
    for (name, n) in [
        ("alpha.safetensors", 12),
        ("alpha.safetensors.part", 3),
        ("beta.safetensors.tmp", 4),
        ("alpha.safetensors.aria2", 1),
        ("unrelated.tmp", 8),
    ] {
        fs::write(rel.join(name), vec![0; n]).unwrap();
    }
    let url = format!("/models/{MODEL_A}/uninstall");
    let r = app
        .req(
            "POST",
            &url,
            json!({"variantId":VARIANT,"scope":"local","cleanResidualsOnly":true}),
            200,
        )
        .await;
    assert_eq!(r["deletedFiles"], 3);
    assert_eq!(r["freedBytes"], 8);
    assert_eq!(r["verifyReport"]["verifiedCount"], 1);
    assert!(rel.join("unrelated.tmp").is_file() && rel.join("alpha.safetensors").is_file());
    assert!(app.get("/models").await["models"][0]["verifyByVariant"]
        .get(VARIANT)
        .is_none());
    app.deploy(MODEL_A).await;
    app.req(
        "POST",
        &url,
        json!({"variantId":VARIANT,"scope":"both"}),
        409,
    )
    .await;
    assert_eq!(app.cloud.count("uninstall"), 0);
    app.req("POST", "/models/other-2.1/switch", variant(), 200)
        .await;
    let r = app
        .req(
            "POST",
            &url,
            json!({"variantId":VARIANT,"scope":"both"}),
            200,
        )
        .await;
    assert_eq!(r["deletedFiles"], 3);
    assert_eq!(r["freedBytes"], 30);
    assert_eq!(r["verifyReport"]["verifiedCount"], 0);
    assert_eq!(r["colabStatus"]["activeModelId"], MODEL_B);
    assert_eq!(fs::read(art.join("work.png")).unwrap(), b"art");
    let again = app
        .req(
            "POST",
            &url,
            json!({"variantId":VARIANT,"scope":"drive"}),
            200,
        )
        .await;
    assert_eq!(again["deletedFiles"], 0);
}

#[tokio::test]
async fn local_cleanup_offline_guard_and_reset_keeps_output() {
    let app = App::new().await;
    app.req("POST", "/colab/disconnect", Value::Null, 200).await;
    let url = format!("/models/{MODEL_A}/uninstall");
    let root = app.state.path().join("models");
    let sub = root.join(MODEL_A).join(VARIANT);
    fs::create_dir_all(&sub).unwrap();
    fs::write(sub.join("alpha.safetensors"), b"safe").unwrap();
    app.req(
        "PATCH",
        "/config",
        json!({"localOutputDir":sub,"idleTimeoutMinutes":3}),
        200,
    )
    .await;
    app.req(
        "POST",
        &url,
        json!({"variantId":VARIANT,"scope":"local"}),
        409,
    )
    .await;
    app.req(
        "POST",
        &url,
        json!({"variantId":VARIANT,"scope":"drive"}),
        409,
    )
    .await;
    assert_eq!(fs::read(sub.join("alpha.safetensors")).unwrap(), b"safe");
    let keep = app.state.path().join(".bc-ticket-user-note");
    let ticket = app
        .state
        .path()
        .join(format!(".bc-ticket-{}", uuid::Uuid::new_v4()));
    fs::write(&ticket, b"abc").unwrap();
    fs::write(&keep, b"keep").unwrap();
    let cleared = app
        .req(
            "POST",
            "/config/maintenance",
            json!({"action":"clear_cache"}),
            200,
        )
        .await;
    assert_eq!(cleared["deletedFiles"], 1);
    assert_eq!(cleared["freedBytes"], 3);
    assert!(keep.is_file() && !ticket.exists());
    let reset = app
        .req(
            "POST",
            "/config/maintenance",
            json!({"action":"reset_config"}),
            200,
        )
        .await;
    assert_eq!(reset["config"]["localOutputDir"], sub.to_str().unwrap());
    assert_eq!(reset["config"]["idleTimeoutMinutes"], 30);
    let saved: Value =
        serde_json::from_slice(&fs::read(app.state.path().join("config.json")).unwrap()).unwrap();
    assert_eq!(saved, reset["config"]);
    app.outputs(false).await;
    let offline = app
        .req(
            "POST",
            &url,
            json!({"variantId":VARIANT,"scope":"local"}),
            200,
        )
        .await;
    assert_eq!(offline["freedBytes"], 4);
    assert_eq!(app.cloud.count("uninstall"), 0);
}

#[cfg(unix)]
#[tokio::test]
async fn local_cleanup_rejects_links_before_any_delete() {
    use std::os::unix::fs::symlink;
    let app = App::new().await;
    let root = app.state.path().join("models");
    let out = app.outputs(false).await;
    fs::create_dir_all(&out).unwrap();
    fs::create_dir_all(&root).unwrap();
    fs::write(out.join("personal.png"), b"keep").unwrap();
    symlink(&out, root.join(MODEL_A)).unwrap();
    let url = format!("/models/{MODEL_A}/uninstall");
    let body = json!({"variantId":VARIANT,"scope":"both"});
    app.req("POST", &url, body.clone(), 409).await;
    assert_eq!(app.cloud.count("uninstall"), 0);
    fs::remove_file(root.join(MODEL_A)).unwrap();
    let dir = root.join(MODEL_A).join(VARIANT);
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join("alpha.safetensors"), b"leave").unwrap();
    symlink(out.join("personal.png"), dir.join("beta.safetensors.tmp")).unwrap();
    app.req("POST", &url, body, 409).await;
    assert_eq!(fs::read(dir.join("alpha.safetensors")).unwrap(), b"leave");
    assert_eq!(fs::read(out.join("personal.png")).unwrap(), b"keep");
}

#[tokio::test]
async fn explicit_local_backup_streams_complete_files_after_drive_gate() {
    let app = App::new().await;
    app.req(
        "POST",
        "/models/minimax-h3/download",
        json!({"variantId":VARIANT,"backupLocal":true}),
        202,
    )
    .await;
    let local = app.state.path().join("models").join(MODEL_A).join(VARIANT);
    timeout(Duration::from_secs(5), async {
        while !local.join("beta.safetensors").exists() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    assert_eq!(
        fs::metadata(local.join("alpha.safetensors")).unwrap().len(),
        12
    );
    assert_eq!(
        fs::metadata(local.join("beta.safetensors")).unwrap().len(),
        6
    );
    assert!(!local.join("alpha.safetensors.part").exists());
    assert_eq!(app.cloud.count("mirror"), 1);
}
