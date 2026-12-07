from anthropic import Anthropic
from dotenv import load_dotenv

# читает файл .env и кладёт ключ в переменные окружения
load_dotenv()

# клиент — объект, через который ходим в API. Ключ он сам найдёт в ANTHROPIC_API_KEY
client = Anthropic()

response = client.messages.create(
    model="claude-sonnet-5-5",
    max_tokens=300,
    messages=[
        {"role": "user", "content": "Объясни в двух предложениях, что такое API."},
    ],
)

# content — список блоков: модель может сначала подумать (thinking), потом ответить (text)
for block in response.content:
    # печатаем только блоки с текстом ответа
    if block.type == "text":
        print(block.text)
print("Токенов на входе:", response.usage.input_tokens)
print("Токенов на выходе:", response.usage.output_tokens)
