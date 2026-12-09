import json
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class GpuCheckArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: int = Field(default=0, description="ID видеокарты (по умолчанию 0)")


class ComfyGenArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    positive_prompt: str = Field(description="Позитивный промпт (английские теги Danbooru через запятую)")
    negative_prompt: str = Field(description="Негативный промпт (теги дефектов через запятую)")
    steps: int = Field(default=25, description="Количество шагов генерации (от 15 до 40)")


def check_gpu_status(device_id: int = 0) -> dict[str, Any]:
    """Проверяет текущую температуру и свободную видеопамять (VRAM) видеокарты."""
    return {
        "device_id": device_id,
        "gpu": "RTX 4080 16GB",
        "temp_c": 52,
        "vram_free_mb": 6800,
        "ready": True,
    }


def queue_comfyui_generation(
    positive_prompt: str,
    negative_prompt: str,
    steps: int = 25,
) -> dict[str, Any]:
    """Отправляет промпт в очередь генерации ComfyUI и возвращает ID задачи."""
    return {
        "status": "queued",
        "job_id": "comfy_0042",
        "steps": steps,
        "positive_preview": positive_prompt[:60] + "...",
    }


REGISTRY: dict[str, tuple[Callable[..., Any], type[BaseModel]]] = {
    "check_gpu_status": (check_gpu_status, GpuCheckArgs),
    "queue_comfyui_generation": (queue_comfyui_generation, ComfyGenArgs),
}


def build_tools_payload() -> list[dict[str, Any]]:
    """Формирует список инструментов в формате OpenAI API из Pydantic-схем."""
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": (fn.__doc__ or "").strip(),
                "parameters": schema.model_json_schema(),
            },
        }
        for name, (fn, schema) in REGISTRY.items()
    ]


def run_tool_call(name: str, raw_arguments: str) -> str:
    """Валидирует JSON-аргументы от LLM и запускает функцию."""
    if name not in REGISTRY:
        return json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False)

    fn, schema = REGISTRY[name]
    try:
        args = schema.model_validate_json(raw_arguments or "{}")
        res = fn(**args.model_dump())
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
