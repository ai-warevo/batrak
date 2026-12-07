import numpy as np

from app.embeddings import embed

texts = [
    "Ищем Go-разработчика в команду платежей",
    "Нужен бэкендер на Golang в финтех",
    "Требуется повар в итальянский ресторан",
]
query = "вакансия backend Go"

vectors = embed(texts + [query])
print("Чисел в одном векторе:", len(vectors[0]))
print("Первые 5:", [round(x, 3) for x in vectors[0][:5]])

q = np.array(vectors[-1])
for text, v in zip(texts, vectors):
    v = np.array(v)
    similarity = q @ v / (np.linalg.norm(q) * np.linalg.norm(v))
    print(f"{similarity:.2f}  {text}")
