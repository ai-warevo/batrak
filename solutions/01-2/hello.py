from anthropic import Anthropic
from dotenv import load_dotenv

# читает файл .env и кладёт ключ в переменные окружения
load_dotenv()

# клиент — объект, через который ходим в API. Ключ он сам найдёт в ANTHROPIC_API_KEY
client = Anthropic()

response = client.messages.create(
    model="claude-sonnet-5-5",
    max_tokens=300,
    # пять сообщений по очереди: user, assistant, user, assistant, user.
    # Ответы assistant пишем сами, руками — модель прочитает всю переписку целиком
    messages=[
        {"role": "user", "content": "Привет! Я переехал в Казань полгода назад."},
        {"role": "assistant", "content": "Привет! Как тебе Казань?"},
        {"role": "user", "content": "Нравится. Ищу тут работу бэкендером."},
        {"role": "assistant", "content": "Понял. Могу помочь с вакансиями и подготовкой к собесам."},
        {"role": "user", "content": "Напомни, в каком городе я живу?"},
    ],
)

# content — список блоков: модель может сначала подумать (thinking), потом ответить (text)
for block in response.content:
    # печатаем только блоки с текстом ответа
    if block.type == "text":
        print(block.text)
print("Токенов на входе:", response.usage.input_tokens)
print("Токенов на выходе:", response.usage.output_tokens)
