from pydantic import BaseModel, ConfigDict, Field


class ComfyPrompt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    positive_prompt: str = Field(
        max_length=600,
        description="Позитивный промпт на английском через запятую (25-35 тегов: качество, персонаж, внешность, одежда, поза, освещение, стиль)",
        examples=[
            "masterpiece, best quality, ultra-detailed, 1girl, solo, cat ears, fluffy tail, cute face, "
            "warm smile, looking at viewer, cozy oversized sweater, bedroom background, soft morning light, "
            "depth of field, 8k, photorealistic, shot on 85mm"
        ],
    )
    negative_prompt: str = Field(
        max_length=400,
        description="Негативный промпт на английском через запятую (15-25 тегов артефактов и плохого качества)",
        examples=[
            "lowres, bad anatomy, bad hands, text, error, missing fingers, extra digit, fewer digits, "
            "cropped, worst quality, low quality, normal quality, jpeg artifacts, watermark, blurry, deformed"
        ],
    )
