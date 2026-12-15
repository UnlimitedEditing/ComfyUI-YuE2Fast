"""ComfyUI node running the official YuE2 inference runtime (vendored yue2_infer 0.1.5).

The official runtime decodes with CUDA graphs + fused attention, which is where YuE2's
advertised ~139 tok/s on an RTX 4090 comes from. ComfyUI's native YuE2 nodes and other
wrappers decode eagerly (~26 tok/s measured on Graydient 4090s).
"""
import dataclasses
import json
import logging
import re
import time
from pathlib import Path

import torch
import folder_paths
import comfy.model_management as mm

from . import lora as LORA

folder_paths.add_model_folder_path("yue2", str(Path(folder_paths.models_dir) / "yue2"))

MODELS = {
    "YuE2-3B": ("m-a-p/YuE2-3B", "14fc6c6f146441b1dd6363fcb2e01e82a6914cb7",
                ["config.json", "generation_config.json", "yue2_generation_config.json",
                 "weights_manifest.json", "qwen.tiktoken", "model.safetensors"]),
    "YuE2-Vae": ("m-a-p/YuE2-Vae", "9a94e1d0ea9f8087e98f77fa88df4a4068104d2a",
                 ["config.json", "weights_manifest.json", "model.safetensors"]),
    # goldhub/YuE2-RS-FTW-4.6B v2: m-a-p's layout, 38 layers instead of 28 (read from config.json).
    "YuE2-RS-FTW-4.6B-v2": ("goldhub/YuE2-RS-FTW-4.6B_v2", "989cd2a56cdf68c3c4eb0da0831c5e0cdafa1f59",
                            ["config.json", "generation_config.json", "yue2_generation_config.json",
                             "weights_manifest.json", "qwen.tiktoken", "model.safetensors"]),
}
BACKBONES = {0: "YuE2-3B", 1: "YuE2-RS-FTW-4.6B-v2"}

_PIPELINE = None
_PIPELINE_BACKBONE = None


def _candidate_roots():
    # Graydient's concept_mapping writes to a shared cache ("<launcher models>/<destination>")
    # that may not be ComfyUI's own models_dir; check every plausible models root.
    roots = [Path(p) for p in folder_paths.get_folder_paths("yue2")]
    for kind in ("checkpoints", "diffusion_models", "vae"):
        try:
            roots += [Path(p).parent / "yue2" for p in folder_paths.get_folder_paths(kind)]
        except Exception:
            pass
    roots.append(Path("/datapool/stablebot/comfyui_launcher_models/yue2"))
    return list(dict.fromkeys(roots))


def _model_dir(name):
    repo, revision, files = MODELS[name]
    roots = [root / name for root in _candidate_roots()]
    for path in roots:
        if all((path / file).is_file() for file in files):
            logging.info("YuE2Fast: using staged %s at %s", name, path)
            return path
    # Pre-staging (concept_mapping) missed: fetch only what is missing.
    target = roots[0]
    logging.warning("YuE2Fast: %s not found locally, downloading to %s", name, target)
    from huggingface_hub import hf_hub_download
    for file in files:
        if not (target / file).is_file():
            hf_hub_download(repo, file, revision=revision, local_dir=str(target))
    return target


def _pipeline(backend, backbone="YuE2-3B"):
    global _PIPELINE, _PIPELINE_BACKBONE
    if _PIPELINE is not None and _PIPELINE_BACKBONE != backbone:
        _PIPELINE = None
        mm.soft_empty_cache()
    if _PIPELINE is None:
        from .yue2.pipeline import YuE2Pipeline
        mm.unload_all_models()
        mm.soft_empty_cache()
        device = mm.get_torch_device()
        total_gib = torch.cuda.get_device_properties(device).total_memory / 2**30
        start = time.perf_counter()
        _PIPELINE = YuE2Pipeline(_model_dir(backbone), _model_dir("YuE2-Vae"), device=str(device),
                                 memory_budget_gib=total_gib, backend=backend,
                                 verify_hashes=False, progress=True)
        _PIPELINE_BACKBONE = backbone
        logging.info("YuE2Fast: pipeline ready (%s) in %.1fs", backbone, time.perf_counter() - start)
    _PIPELINE.backend = backend
    return _PIPELINE


class YuE2FastSong:
    CATEGORY = "audio/YuE2Fast"
    FUNCTION = "generate"
    RETURN_TYPES = ("AUDIO", "STRING", "STRING")
    RETURN_NAMES = ("audio", "score_abc", "score_package")
    DESCRIPTION = "Style + lyrics -> 48 kHz stereo song using the official YuE2 runtime (CUDA-graph decoding)."

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "style": ("STRING", {"multiline": True, "default": "English, warm female vocal, melodic piano pop, gentle drums, 90 BPM"}),
            "lyrics": ("STRING", {"multiline": True, "default": "", "tooltip": "[Verse]/[Chorus]/... tagged lyrics. Blank = instrumental."}),
            "planning": (["full", "melody", "off"], {"default": "full", "tooltip": "full: melody+chords score first; melody: melody only; off: no score."}),
            "seed": ("INT", {"default": 831001, "min": 0, "max": 0x7FFFFFFFFFFFFFFF}),
            "max_abc_tokens": ("INT", {"default": 3072, "min": 64, "max": 8192, "tooltip": "Ceiling on score tokens. Long lyric sheets need more."}),
            "max_duration": ("INT", {"default": 120, "min": 10, "max": 360, "tooltip": "Ceiling in seconds (25 music tokens/s). The model usually ends earlier."}),
            "acoustic_steps": ("INT", {"default": 32, "min": 1, "max": 128}),
        }, "optional": {
            "temperature": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 5.0, "step": 0.05}),
            "top_p": ("FLOAT", {"default": 0.95, "min": 0.01, "max": 1.0, "step": 0.01}),
            "top_k": ("INT", {"default": 100, "min": 1, "max": 1000}),
            "repetition_penalty": ("FLOAT", {"default": 1.2, "min": 0.1, "max": 3.0, "step": 0.01}),
            "guidance": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 20.0, "step": 0.01, "tooltip": "0 = model default (1.0, or 1.01 for planning=off). Values != 1 run two branches (slower)."}),
            "backend": (["torch", "torch-eager"], {"default": "torch", "tooltip": "torch = CUDA graphs (fast). torch-eager = fallback."}),
            # Optional so workflows saved before this input existed still validate.
            "abc": ("STRING", {"forceInput": True, "tooltip": "Supplied score (e.g. from YuE2 Fast Transcribe). Skips score planning; use planning=melody for covers."}),
            "instrumental": ("INT", {"default": 0, "min": 0, "max": 2, "tooltip": "2 = vocals only (a cappella): the score's instrument voice becomes rests, chord symbols are dropped from the vocal line, the style says a cappella / no instruments, lyrics are kept. 1 = force an instrumental: the score's V: Vocal voice becomes rests (chords kept), vocal sections become interlude, lyrics are dropped and the style says so. Without a supplied score, the score is planned first (using your lyrics as a section skeleton) and then stripped."}),
            "lora_on": ("INT", {"default": 0, "min": 0, "max": 2, "tooltip": "1 = Two Steps From Hell LoRA pair (AR + NAR, epic orchestral trailer music). 2 = Instrumental-CoT LoRA (AR only): instrumentals planned from section tags in `lyrics` ([instrumental] / [intro] [verse]... / [intro 0:00-0:15]...), forces cot=full, no voice stripping. 0 = base model. Applied as forward-time deltas."}),
            "lora_ar_scale": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0, "step": 0.05, "tooltip": "AR (planning) adapter strength. -1 = the adapter's recommended (SFH 0.5, instrumental-cot 1.0)."}),
            "lora_nar_scale": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0, "step": 0.05, "tooltip": "NAR (synthesis) strength, Two Steps From Hell only (0.3-0.7 recommended). -1 = its default 0.5. Ignored by instrumental-cot."}),
            "model": ("INT", {"default": 0, "min": 0, "max": 1, "tooltip": "Backbone. 0 = m-a-p YuE2-3B (28 layers). 1 = goldhub YuE2-RS-FTW-4.6B v2 (38 layers, ~1.3x slower; the 3B LoRAs are disabled on it)."}),
            "cot": ("INT", {"default": 0, "min": 0, "max": 3, "tooltip": "Score-planning mode as a number (Graydient slots 4-8 are numeric only). 0 = auto (the `planning` widget for text mode; for a supplied score: chord symbols -> full, else melody). 1 = full (melody + chords). 2 = melody only. 3 = off (no score at all: a supplied score is ignored and only style/lyrics/seed are used)."}),
        }}

    def generate(self, style, lyrics, planning, seed, max_abc_tokens, max_duration, acoustic_steps,
                 temperature=1.0, top_p=0.95, top_k=100, repetition_penalty=1.2, guidance=0.0, backend="torch", abc=None,
                 instrumental=0, lora_on=0, lora_ar_scale=-1.0, lora_nar_scale=-1.0, model=0, cot=0):
        backbone = BACKBONES.get(int(model), "YuE2-3B")
        if backbone != "YuE2-3B" and int(lora_on):
            logging.warning("YuE2Fast: the 3B LoRAs address layers by index and do not fit %s; ignoring lora_on", backbone)
            lora_on = 0
        abc = (abc or "").strip() or None
        lora_on = int(lora_on)
        if lora_on == 2:
            # Instrumental-CoT LoRA: the model plans its own score from tag-only lyrics. Wants cot=full, a
            # supplied score is ignored (it plans its own), and the voice-stripping path must stay off.
            from .abc_input import clean_section_plan
            lyrics = clean_section_plan(lyrics)
            cot, abc, instrumental = 1, None, 0
        explicit_cot = {1: "full", 2: "melody", 3: "off"}.get(int(cot))
        if explicit_cot:
            planning = explicit_cot
        if planning == "off" and abc is not None:
            # The runtime rejects a supplied score with cot=off; "off" means the score isn't used at all.
            logging.info("YuE2Fast: cot=off, ignoring the supplied %d-char score", len(abc))
            abc = None
        vocals_only = int(instrumental) == 2
        instrumental = int(instrumental) == 1
        plan_lyrics, plan_first = lyrics, False
        if instrumental:
            from .abc_input import instrumental_style, make_instrumental
            style = instrumental_style(style)
            lyrics = ""
            if abc is not None:
                abc = make_instrumental(abc)
            elif planning != "off":
                plan_first = True
        elif vocals_only:
            from .abc_input import vocals_only_style, make_vocals_only
            style = vocals_only_style(style)
            if abc is not None:
                abc = make_vocals_only(abc)
            elif planning != "off":
                plan_first = True
        if abc is not None and not explicit_cot:
            # Auto: a supplied score decides the mode: chord symbols -> full, melody-only -> melody
            # (matches the official cover recipe and SheetSage2's with-chords fallback). A model-written
            # score always has chords, so a re-rendered score PNG is always "full" unless cot overrides.
            planning = "full" if re.search(r'"[^"]+"', abc.split("K:", 1)[-1]) else "melody"
        # Log what the host actually passed in (Graydient field mappings are otherwise invisible).
        logging.info("YuE2Fast inputs: %s", json.dumps({
            "planning": planning, "cot": int(cot), "seed": seed, "max_abc_tokens": max_abc_tokens, "max_duration": max_duration,
            "acoustic_steps": acoustic_steps, "guidance": guidance, "backend": backend, "instrumental": instrumental, "vocals_only": vocals_only,
            "model": backbone, "lora_on": bool(lora_on), "lora_ar_scale": lora_ar_scale, "lora_nar_scale": lora_nar_scale,
            "style": style[:200], "lyrics_chars": len(lyrics), "lyrics_head": lyrics[:120],
            "abc_chars": len(abc or "")}))
        pipe = _pipeline(backend, backbone)
        if lora_on:
            LORA.apply_lora(pipe._load_model(), {1: "two-steps-from-hell", 2: "instrumental-cot"}[lora_on],
                            lora_ar_scale, lora_nar_scale)
        else:
            LORA.disable_all(pipe._load_model())
        pipe.generation_config = dataclasses.replace(pipe.generation_config, ode_steps=int(acoustic_steps))
        semantic_max = int(max_duration) * 25
        abc_sampling = {"max_tokens": int(max_abc_tokens), "min_tokens": min(32, int(max_abc_tokens))}

        def attempt(fn, **kw):
            try:
                return fn(**kw)
            except RuntimeError as exc:
                if pipe.backend == "torch-eager" or isinstance(exc, torch.cuda.OutOfMemoryError):
                    raise
                logging.warning("YuE2Fast: CUDA-graph backend failed (%s); retrying eager", exc)
                pipe.backend = "torch-eager"
                return fn(**kw)

        if plan_first:
            plan = attempt(pipe.plan, style=style, lyrics=plan_lyrics, cot=planning, seed=int(seed),
                           abc_sampling=abc_sampling, cancelled=mm.processing_interrupted)
            if plan.abc:
                abc = (make_vocals_only if vocals_only else make_instrumental)(plan.abc)
                if not explicit_cot:
                    planning = "full" if re.search(r'"[^"]+"', abc.split("K:", 1)[-1]) else "melody"
                logging.info("YuE2Fast %s: planned %d score tokens, voices stripped", "vocals-only" if vocals_only else "instrumental", len(plan.abc_ids))
        kwargs = dict(style=style, lyrics=lyrics, cot=planning, seed=int(seed), abc=abc,
                      cfg_scale=None if guidance == 0 else float(guidance),
                      abc_sampling=abc_sampling,
                      semantic_sampling={"max_tokens": semantic_max, "min_tokens": min(200, semantic_max),
                                         "temperature": float(temperature), "top_p": float(top_p),
                                         "top_k": int(top_k), "repetition_penalty": float(repetition_penalty)},
                      cancelled=mm.processing_interrupted)
        song = attempt(pipe, **kwargs)
        timing = song.timing
        summary = {phase: {k: timing[phase].get(k) for k in ("output_tokens", "seconds", "output_tps", "execution", "attention")}
                   for phase in ("abc", "semantic")}
        summary.update(nar_seconds=timing["nar_seconds"], vae_seconds=timing["vae_seconds"],
                       e2e_seconds=timing["e2e_seconds"], audio_seconds=len(song.audio) / song.sample_rate,
                       truncated=song.truncated, load=timing["load"])
        logging.info("YuE2Fast timing: %s", json.dumps(summary, default=str))
        waveform = torch.from_numpy(song.audio).T.unsqueeze(0).float().contiguous()
        from .score import package
        score_package = package(abc=song.abc or "", style=style, lyrics=lyrics, seed=int(seed), planning=planning,
                                max_duration=int(max_duration), acoustic_steps=int(acoustic_steps),
                                audio_seconds=round(summary["audio_seconds"], 2), truncated=song.truncated,
                                instrumental=instrumental)
        return ({"waveform": waveform, "sample_rate": song.sample_rate}, song.abc or "", score_package)


NODE_CLASS_MAPPINGS = {"YuE2FastSong": YuE2FastSong}
NODE_DISPLAY_NAME_MAPPINGS = {"YuE2FastSong": "YuE2 Fast Song (official runtime)"}
