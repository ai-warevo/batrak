import numpy as np

from app.embeddings import embed

# пять своих фраз: две про то же, что запрос, но другими словами, остальные — мимо
texts = [
    "Нужен программист, который пишет серверную часть",
    "Ищем бэкендера на Golang в финтех",
    "Уволили с прошлого места, теперь сижу без дохода",
    "Требуется повар в итальянский ресторан",
    "Завтра обещают дождь и сильный ветер",
]
# в запросе нет ни одного слова из первой и третьей фразы
query = "вакансия backend-разработчика"

vectors = embed(texts + [query])
print("Чисел в одном векторе:", len(vectors[0]))
print("Первые 5:", [round(x, 3) for x in vectors[0][:5]])

q = np.array(vectors[-1])
for text, v in zip(texts, vectors):
    v = np.array(v)
    similarity = q @ v / (np.linalg.norm(q) * np.linalg.norm(v))
    print(f"{similarity:.2f}  {text}")

# вторая пара без общих слов: сравним фразы между собой
a, b = np.array(vectors[2]), np.array(embed(["Я потерял работу и ищу новую"])[0])
print(f"{a @ b / (np.linalg.norm(a) * np.linalg.norm(b)):.2f}  «{texts[2]}» и «Я потерял работу и ищу новую»")
