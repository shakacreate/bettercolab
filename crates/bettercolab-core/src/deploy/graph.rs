//! Trusted ComfyUI API graphs are scoped to the exact model, variant and git
//! SHA. Client-supplied params can replace values, never nodes or classes.
use super::*;
use serde_json::Map;

fn builtin(mid: &str, variant: &Value, task: &str) -> Option<Value> {
    let files = variant["files"].as_array()?;
    let by_role = |role: &str, needle: &str| {
        files
            .iter()
            .find(|f| {
                f["role"] == role
                    && f["filename"]
                        .as_str()
                        .is_some_and(|s| s.to_ascii_lowercase().contains(needle))
            })
            .and_then(|f| f["id"].as_str())
            .map(|s| format!("$file.{s}"))
    };
    let (wan, flux) = match (mid, task) {
        ("wan-2.1" | "wan-2-1", "t2v") => (true, false),
        ("flux-1-dev", "t2i") => (false, true),
        ("qwen-image-2.1" | "qwen-image-2-1", "t2i" | "i2i") => (false, false),
        _ => return None,
    };
    if let Some(checkpoint) = by_role("checkpoint", "").filter(|_| flux) {
        // Comfy-Org's fused FLUX checkpoint exposes MODEL, CLIP and VAE.
        return Some(json!({
            "1":{"class_type":"CheckpointLoaderSimple","inputs":{"ckpt_name":checkpoint}},
            "4":{"class_type":"CLIPTextEncode","inputs":{"clip":["1",1],"text":"$param.prompt"}},
            "5":{"class_type":"CLIPTextEncode","inputs":{"clip":["1",1],"text":""}},
            "6":{"class_type":"EmptySD3LatentImage","inputs":{"width":"$width","height":"$height","batch_size":1}},
            "7":{"class_type":"KSampler","inputs":{"model":["1",0],"seed":"$param.seed","steps":"$param.steps",
                "cfg":1.0,"sampler_name":"euler","scheduler":"simple","positive":["11",0],"negative":["5",0],"latent_image":["6",0],"denoise":1.0}},
            "8":{"class_type":"VAEDecode","inputs":{"samples":["7",0],"vae":["1",2]}},
            "9":{"class_type":"SaveImage","inputs":{"images":["8",0],"filename_prefix":"BetterColab"}},
            "11":{"class_type":"FluxGuidance","inputs":{"conditioning":["4",0],"guidance":3.5}}
        }));
    }
    if !wan && !flux {
        if let Some(encoder) = by_role("text_encoder", "qwen3vl_8b_") {
            let edit = task == "i2i";
            let mut graph = json!({
                "1":{"class_type":"UNETLoader","inputs":{"unet_name":by_role("diffusion_model","")?,"weight_dtype":"default"}},
                "2":{"class_type":"CLIPLoader","inputs":{"clip_name":encoder,"type":"qwen_image","device":"default"}},
                "3":{"class_type":"VAELoader","inputs":{"vae_name":by_role("vae","")?}},
                "4":{"class_type":"TextEncodeQwenImage21","inputs":{"clip":["2",0],"prompt":"$param.prompt",
                    "negative_prompt":"","resolution":1024}},
                "6":{"class_type":"EmptyLatentImage","inputs":{"width":"$width","height":"$height","batch_size":1}},
                "7":{"class_type":"KSampler","inputs":{"model":["11",0],"seed":"$param.seed",
                    "steps":if edit {json!(25)}else{json!("$param.steps")},
                    "cfg":if edit{json!(1.0)}else{json!("$param.cfg")},
                    "sampler_name":"euler","scheduler":"simple","positive":["4",0],"negative":["4",1],
                    "latent_image":if edit {json!(["4",2])}else{json!(["6",0])},
                    "denoise":if edit {json!("$param.denoise")}else{json!(1.0)}}},
                "8":{"class_type":"VAEDecode","inputs":{"samples":["7",0],"vae":["3",0]}},
                "9":{"class_type":"SaveImage","inputs":{"images":["8",0],"filename_prefix":"BetterColab"}},
                "11":{"class_type":"QwenImage21Cache","inputs":{"model":["1",0],"device":"auto","dtype":"default"}}
            });
            if edit {
                graph.as_object_mut()?.remove("6");
                graph["12"] = json!({"class_type":"LoadImage","inputs":{"image":"$param.refImage"}});
                graph["4"]["inputs"]["images.image_1"] = json!(["12", 0]);
                graph["4"]["inputs"]["vae"] = json!(["3", 0]);
            }
            return Some(graph);
        }
    }
    let mut graph = json!({
        "1":{"class_type":"UNETLoader","inputs":{"unet_name":by_role("diffusion_model","")?,"weight_dtype":"default"}},
        "2":{"class_type":"CLIPLoader","inputs":{"clip_name":by_role("text_encoder","")?,"type":if wan {"wan"}else{"qwen_image"},"device":"default"}},
        "3":{"class_type":"VAELoader","inputs":{"vae_name":by_role("vae","")?}},
        "4":{"class_type":"CLIPTextEncode","inputs":{"clip":["2",0],"text":"$param.prompt"}},
        "5":{"class_type":"CLIPTextEncode","inputs":{"clip":["2",0],"text":""}},
        "6":{"class_type":"EmptySD3LatentImage","inputs":{"width":"$width","height":"$height","batch_size":1}},
        "7":{"class_type":"KSampler","inputs":{"model":["1",0],"seed":"$param.seed","steps":"$param.steps",
            "cfg":"$param.cfg","sampler_name":"euler","scheduler":"simple","positive":["4",0],"negative":["5",0],"latent_image":["6",0],"denoise":1.0}},
        "8":{"class_type":"VAEDecode","inputs":{"samples":["7",0],"vae":["3",0]}},
        "9":{"class_type":"SaveImage","inputs":{"images":["8",0],"filename_prefix":"BetterColab"}}
    });
    if wan {
        graph["6"] = json!({"class_type":"EmptyHunyuanLatentVideo","inputs":{"width":"$width","height":"$height","length":81,"batch_size":1}});
        graph["7"]["inputs"]["model"] = json!(["11", 0]);
        graph["7"]["inputs"]["cfg"] = json!(5.0);
        graph["7"]["inputs"]["sampler_name"] = json!("uni_pc");
        graph["11"] =
            json!({"class_type":"ModelSamplingSD3","inputs":{"model":["1",0],"shift":8.0}});
        graph["9"] = json!({"class_type":"CreateVideo","inputs":{"images":["8",0],"fps":16.0}});
        graph["10"] = json!({"class_type":"SaveVideo","inputs":{"video":["9",0],"filename_prefix":"BetterColab","format":"mp4","codec":"h264"}});
    } else if flux {
        graph["2"] = json!({"class_type":"DualCLIPLoader","inputs":{"clip_name1":by_role("text_encoder","t5")?,"clip_name2":by_role("text_encoder","clip")?,"type":"flux","device":"default"}});
        graph["11"] =
            json!({"class_type":"FluxGuidance","inputs":{"conditioning":["4",0],"guidance":3.5}});
        graph["7"]["inputs"]["positive"] = json!(["11", 0]);
        graph["7"]["inputs"]["cfg"] = json!(1.0);
    } else {
        graph["11"] =
            json!({"class_type":"ModelSamplingAuraFlow","inputs":{"model":["1",0],"shift":3.1}});
        graph["7"]["inputs"]["model"] = json!(["11", 0]);
        if task == "i2i" {
            graph["12"] = json!({"class_type":"LoadImage","inputs":{"image":"$param.refImage"}});
            graph["6"] =
                json!({"class_type":"VAEEncode","inputs":{"pixels":["12",0],"vae":["3",0]}});
            graph["7"]["inputs"]["steps"] = json!(25);
            graph["7"]["inputs"]["cfg"] = json!(4.0);
            graph["7"]["inputs"]["denoise"] = json!("$param.denoise");
        }
    }
    Some(graph)
}

pub(super) async fn workflows(input: &Value) -> Result<Map<String, Value>> {
    let m = &input["manifest"];
    let v = &input["variant"];
    let mid = component(m, "id")?;
    let base = Path::new(field(input, "stateDir")?)
        .join("workflows")
        .join(mid)
        .join(component(v, "id")?)
        .join(component(&m["pinnedEnv"], "engineCommit")?);
    let mut out = Map::new();
    for task in array(m, "tasks")? {
        let id = component(task, "id")?;
        let path = base.join(format!("{id}.json"));
        let graph = match tokio::fs::symlink_metadata(&path).await {
            Ok(meta) => {
                ensure!(
                    meta.is_file() && meta.len() <= 4_194_304,
                    "invalid API graph"
                );
                serde_json::from_slice(&tokio::fs::read(&path).await?)?
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                let Some(g) = builtin(mid, v, id) else {
                    continue;
                };
                g
            }
            Err(e) => return Err(e.into()),
        };
        ensure!(
            graph.as_object().is_some_and(|g| !g.is_empty()
                && g.values()
                    .all(|n| n["class_type"].is_string() && n["inputs"].is_object())),
            "invalid workflow"
        );
        out.insert(id.to_owned(), graph);
    }
    ensure!(
        !out.is_empty(),
        "no compatible API graph for pinned engine/model"
    );
    Ok(out)
}

fn substitute(value: &mut Value, bindings: &Map<String, Value>) -> Result<()> {
    match value {
        Value::Object(m) => {
            for x in m.values_mut() {
                substitute(x, bindings)?
            }
        }
        Value::Array(a) => {
            for x in a {
                substitute(x, bindings)?
            }
        }
        Value::String(s)
            if s.starts_with("$param.")
                || s.starts_with("$file.")
                || matches!(s.as_str(), "$width" | "$height") =>
        {
            *value = bindings
                .get(s)
                .context("missing graph parameter or weight")?
                .clone()
        }
        _ => (),
    }
    Ok(())
}
pub(super) fn bind(graph: &mut Value, variant: &Value, params: &Value) -> Result<()> {
    let mut bindings = Map::new();
    for (k, v) in params.as_object().context("invalid params")? {
        bindings.insert(format!("$param.{k}"), v.clone());
    }
    for f in array(variant, "files")? {
        bindings.insert(
            format!("$file.{}", field(f, "id")?),
            json!(component(f, "filename")?),
        );
    }
    if let Some((w, h)) = params
        .get("resolution")
        .or_else(|| params.get("aspect"))
        .and_then(Value::as_str)
        .and_then(|s| s.split_once('x'))
    {
        bindings.insert("$width".into(), json!(w.parse::<u32>()?));
        bindings.insert("$height".into(), json!(h.parse::<u32>()?));
    }
    for node in graph.as_object_mut().context("invalid graph")?.values_mut() {
        substitute(&mut node["inputs"], &bindings)?;
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn qwen_21_reference_uses_the_pinned_encoder_latent() {
        let v = json!({"files":[{"id":"net","filename":"qwen_image_2.1_int8_convrot.safetensors","role":"diffusion_model"},
            {"id":"enc","filename":"qwen3vl_8b_int8_convrot.safetensors","role":"text_encoder"},
            {"id":"vae","filename":"qwen_image_2.1_vae_bf16.safetensors","role":"vae"}]});
        let mut g = builtin("qwen-image-2.1", &v, "i2i").unwrap();
        bind(&mut g, &v, &json!({"prompt":"offline","seed":42,"refImage":"fixture.png","denoise":0.8})).unwrap();
        assert_eq!(g["4"]["class_type"], "TextEncodeQwenImage21");
        assert_eq!(g["4"]["inputs"]["images.image_1"], json!(["12",0]));
        assert_eq!(g["7"]["inputs"]["latent_image"], json!(["4",2]));
        assert_eq!(g["7"]["inputs"]["denoise"], json!(0.8));
        assert!(g.get("6").is_none());
    }
    #[test]
    fn fused_flux_graph_uses_checkpoint_outputs() {
        let v = json!({"files":[{"id":"model","filename":"flux1-dev-fp8.safetensors","role":"checkpoint"}]});
        let mut g = builtin("flux-1-dev", &v, "t2i").unwrap();
        bind(&mut g, &v, &json!({"prompt":"offline","seed":42,"steps":20,"resolution":"512x512"})).unwrap();
        assert_eq!(g["1"]["class_type"], "CheckpointLoaderSimple");
        assert_eq!(g["1"]["inputs"]["ckpt_name"], "flux1-dev-fp8.safetensors");
        assert_eq!(g["4"]["inputs"]["clip"], json!(["1",1]));
        assert_eq!(g["8"]["inputs"]["vae"], json!(["1",2]));
        assert_eq!(g["7"]["inputs"]["model"], json!(["1",0]));
    }
    #[test]
    fn workflow_binds_data_without_interpreting_prompt() {
        let v = json!({"files":[{"id":"net","filename":"model.safetensors","role":"diffusion_model"},{"id":"enc","filename":"t5.bin","role":"text_encoder"},{"id":"v","filename":"v.bin","role":"vae"}]});
        let mut g = builtin("wan-2.1", &v, "t2v").unwrap();
        bind(
            &mut g,
            &v,
            &json!({"prompt":"$file.net","seed":5,"steps":7,"resolution":"832x480"}),
        )
        .unwrap();
        assert_eq!(g["4"]["inputs"]["text"], "$file.net");
        assert_eq!(g["6"]["inputs"]["width"], 832);
        assert_eq!(g["1"]["inputs"]["unet_name"], "model.safetensors");
        assert!(builtin("flux-1-dev", &v, "t2i").is_none());
    }
}
