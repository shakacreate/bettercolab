"""Trusted, fixed native worker source pushed to the runtime, never run on the desktop.

Custom repositories may ship a pinned bettercolab_adapter.py implementing
load_model(weights_dir) and generate(model, task_id, params, output_dir, stop_event)
returning a path under output_dir. Other adapters are selected by manifest, not by
an API-supplied Python expression, module or command.
"""

SOURCE = r'''
import gc, json, os, shutil, sys, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import torch

sys.path.insert(0, str(Path.cwd()))
cfg = json.loads(Path(sys.argv[1]).read_text())
weights, output = Path(cfg['weights']), Path(cfg['output']).resolve()
model_id = cfg['model']
if not torch.cuda.is_available():
    raise RuntimeError('GPU unavailable')
if cfg['engine'] == 'diffusers':
    from diffusers import DiffusionPipeline
    model = DiffusionPipeline.from_pretrained(
        str(weights), local_files_only=True, trust_remote_code=False,
        torch_dtype=getattr(torch, {'FP16':'float16', 'BF16':'bfloat16'}[cfg['precision']])
    ).to('cuda')
    def generate(model, task, p, directory, stop):
        if task != 't2i':
            raise ValueError('provide pinned custom adapter for this task')
        args = {'prompt':p['prompt'], 'generator':torch.Generator('cuda').manual_seed(p['seed'])}
        if 'aspect' in p:
            args['width'], args['height'] = map(int,p['aspect'].split('x'))
        if 'steps' in p:
            args['num_inference_steps'] = p['steps']
        if 'cfg' in p:
            args['guidance_scale'] = p['cfg']
        def interrupt(pipe, index, timestep, kwargs):
            if stop.is_set():
                raise InterruptedError
            return kwargs
        result = model(**args, callback_on_step_end=interrupt)
        file = directory / (uuid.uuid4().hex + '.png')
        result.images[0].save(file)
        return file
elif Path('bettercolab_adapter.py').is_file():
    from bettercolab_adapter import load_model, generate
    model = load_model(weights)
elif model_id == 'cosyvoice-2':
    import base64, tempfile
    import soundfile as sf
    for name in ("Matcha-TTS", "whisper"):
        sys.path.insert(0, str(Path.cwd() / "custom_nodes" / name))
    from cosyvoice.cli.cosyvoice import AutoModel
    model = AutoModel(model_dir=str(weights), fp16=True)
    def generate(model, task, p, directory, stop):
        if task != "tts":
            raise ValueError("unsupported speech task")
        # Official CosyVoice2 zero-shot example, pinned with the engine.
        ref = Path("asset/zero_shot_prompt.wav")
        transcript = "希望你以后能够做的比我还好呦。"
        chunks = []
        with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
            if p.get("referenceWav"):
                ref = Path(temp) / "reference.wav"
                ref.write_bytes(base64.b64decode(p["referenceWav"], validate=True))
                transcript = p["referenceText"]
            for item in model.inference_zero_shot(p["text"], transcript, str(ref), stream=False, speed=p.get("speed", 1.0)):
                if stop.is_set():
                    raise InterruptedError
                chunks.append(item["tts_speech"].detach().float().cpu())
        if not chunks:
            raise RuntimeError("empty audio")
        file = directory / (uuid.uuid4().hex + ".wav")
        sf.write(str(file), torch.cat(chunks, dim=-1).reshape(-1).numpy(), model.sample_rate, subtype="PCM_16")
        return file
else:
    raise RuntimeError('no native worker binding for this repository')

guard = threading.Lock()
running = {}
history = {}

def infer(key, data, stop):
    try:
        with torch.inference_mode():
            torch.manual_seed(data['params']['seed'])
            path = Path(generate(model, data['task'], data['params'], output, stop)).resolve()
            if stop.is_set():
                raise InterruptedError
            if path.parent != output or not path.is_file():
                raise ValueError('unexpected worker output')
            result = {'status':{'completed':True,'status_str':'success'},
                      'outputs':{'native':{'artifacts':[{'filename':path.name,'type':'output'}]}}}
    except Exception as exc:
        # Never return traceback, embedded credentials or raw user params.
        result = {'status':{'completed':False,'status_str':'error','error':type(exc).__name__}}
    with guard:
        history[key] = result
        running.pop(key, None)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def respond(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(b)))
        self.end_headers()
        self.wfile.write(b)
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/system_stats':
            free, total = torch.cuda.mem_get_info()
            return self.respond({'devices':[{'vram_total':total, 'vram_free':free, 'type':'cuda'}]})
        if url.path == '/queue':
            with guard:
                entries = [[0, k, {}, {'client_id': k}] for k in running]
            return self.respond({'queue_running':entries, 'queue_pending':[]})
        if url.path == '/history':
            with guard:
                latest = {k:{'prompt':[0,k,{}, {'client_id':k}]} for k in list(history)[-8:]}
            return self.respond(latest)
        if url.path.startswith('/history/'):
            key = url.path.split('/')[-1]
            return self.respond({key:history[key]} if key in history else {})
        if url.path == '/view':
            file = (output / parse_qs(url.query).get('filename',[''])[0]).resolve()
            if file.parent == output and file.is_file():
                self.send_response(200)
                self.send_header('Content-Length',str(file.stat().st_size))
                self.end_headers()
                with file.open('rb') as f:
                    shutil.copyfileobj(f, self.wfile)
                return
        self.respond({},404)
    def do_POST(self):
        global model
        size = int(self.headers.get('Content-Length', 0))
        if not 0 < size <= (1 << 23):
            return self.respond({},400)
        data = json.loads(self.rfile.read(size))
        with guard:
            if self.path == '/interrupt':
                key = data['prompt_id']
                if key in running:
                    running[key].set()
                return self.respond({})
            if running:
                return self.respond({},409)
            if self.path == '/free':
                model = None
                gc.collect()
                torch.cuda.empty_cache()
                return self.respond({})
            if self.path == '/prompt' and model is not None:
                key = data.get('prompt_id') or uuid.uuid4().hex
                stop = running[key] = threading.Event()
                threading.Thread(target=infer,args=(key,data,stop),daemon=True).start()
                return self.respond({'prompt_id':key})
        self.respond({},404)

ThreadingHTTPServer(('127.0.0.1',cfg['port']),Handler).serve_forever()
'''
