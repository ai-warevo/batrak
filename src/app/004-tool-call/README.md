# 004-tool-call — Reference Implementation (LLM Tool Calling & Structured Output)


## Sample Execution Output (`make run`)

```text
axel batrak (main >) $ make run
cd src && uv run python -m app.main
--- TOOL CALLING (GEMMA 3) ---
[tokens] in: 502, out: 141
[turn 1] -> вызов: check_gpu_status({})
[turn 1] <- ответ: {"device_id": 0, "gpu": "RTX 4080 16GB", "temp_c": 52, "vram_free_mb": 6800, "ready": true}
[turn 1] -> вызов: queue_comfyui_generation({
"positive_prompt": "girl, cat ears, cute, hair, eyes, smile, face, skin, hair, clothes, outfit, body, pose, background, light, shadow, art, illustration, drawing, painting, beautiful",
"negative_prompt": "tags, defects",
"steps": -1
})
[turn 1] <- ответ: {"status": "queued", "job_id": "comfy_0042", "steps": -1, "positive_preview": "girl, cat ears, cute, hair, eyes, smile, face, skin, hair, c..."}
[tokens] in: 763, out: 10
[time] ask_tools: 3.22 сек

ОТВЕТ МОДЕЛИ:
 Ок, задача поставлена в очередь.
axel batrak (main >) $ pwd
/home/node/workspace/batrak
```
