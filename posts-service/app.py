from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

import consul
import json
from typing import Dict, List
import logging
from prometheus_client import Counter, generate_latest, CONTENT_TYPE_LATEST
from confluent_kafka import Consumer
import threading
import time
from contextlib import asynccontextmanager

# ============================================================
# 🔹 CONFIGURAÇÃO DE LOG
# ============================================================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("posts-service")

# ============================================================
# 🔹 BANCO EM MEMÓRIA
# ============================================================
posts_db: Dict[int, dict] = {}
post_id_counter = 1

# ============================================================
# 🔹 MÉTRICAS PROMETHEUS
# ============================================================
POST_CREATIONS = Counter('post_creations_total', 'Total de posts criados')
POST_VIEWS = Counter('post_views_total', 'Total de visualizações de posts')

# ============================================================
# 🔹 MODELO Pydantic
# ============================================================
class PostCreate(BaseModel):
    text: str
    user_id: int


# ============================================================
# 🔹 REGISTRO CONSUL
# ============================================================
def register_service():
    try:
        consul_client = consul.Consul(host='consul', port=8500)

        services = consul_client.agent.services()
        if 'posts-service-1' in services:
            consul_client.agent.service.deregister('posts-service-1')

        consul_client.agent.service.register(
            name='posts-service',
            service_id='posts-service-1',
            address='posts-service',
            port=8002,
            tags=['soa', 'posts', 'rest'],
            check=consul.Check.http(
                url="http://posts-service:8002/health",
                interval="10s",
                timeout="5s",
                deregister="30s"
            )
        )

        logger.info("Serviço posts-service registrado no Consul.")
    except Exception as e:
        logger.error(f"Erro ao registrar no Consul: {e}")


# ============================================================
# 🔹 AGUARDAR CONSUL
# ============================================================
def wait_for_consul():
    for attempt in range(30):
        try:
            consul.Consul(host='consul', port=8500).agent.self()
            logger.info("Consul disponível.")
            return True
        except Exception:
            logger.warning(f"Consul indisponível... tentativa {attempt+1}/30")
            time.sleep(2)

    logger.error("Consul não respondeu a tempo.")
    return False


# ============================================================
# 🔹 AGUARDAR KAFKA
# ============================================================
def wait_for_kafka():
    from kafka import KafkaConsumer
    from kafka.errors import NoBrokersAvailable

    logger.info("Aguardando Kafka...")

    for attempt in range(30):
        try:
            consumer = KafkaConsumer(
                bootstrap_servers=["kafka:29092"],
                request_timeout_ms=8000
            )
            consumer.topics()
            consumer.close()

            logger.info("Kafka disponível.")
            return True

        except NoBrokersAvailable:
            logger.warning(f"Kafka offline... tentativa {attempt + 1}/30")
            time.sleep(3)
        except Exception as e:
            logger.warning(f"Erro ao conectar no Kafka: {e}")
            time.sleep(3)

    logger.error("Kafka não respondeu a tempo.")
    return False


# ============================================================
# 🔹 KAFKA CONSUMER
# ============================================================
def kafka_consumer():
    try:
        consumer = Consumer({
            "bootstrap.servers": "kafka:29092",
            "group.id": "posts-service-consumer",
            "auto.offset.reset": "earliest"
        })

        consumer.subscribe(["post-events", "user-events"])
        logger.info("Consumidor Kafka iniciado.")

        while True:
            msg = consumer.poll(1.0)

            if msg is None:
                continue

            if msg.error():
                logger.error(f"Erro consumidor Kafka: {msg.error()}")
                continue

            try:
                event = json.loads(msg.value().decode("utf-8"))
                logger.info(f"Evento recebido no posts-service: {event}")
            except Exception as e:
                logger.error(f"Erro ao processar evento Kafka: {e}")

    except Exception as e:
        logger.error(f"Falha no consumidor Kafka: {e}")


# ============================================================
# 🔹 LIFESPAN FASTAPI
# ============================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🔧 Iniciando Posts Service...")

    logger.info("⏳ Aguardando dependências...")
    wait_for_consul()
    wait_for_kafka()

    register_service()

    kafka_thread = threading.Thread(target=kafka_consumer, daemon=True)
    kafka_thread.start()

    logger.info("✅ Posts Service iniciado.")
    yield
    logger.info("🛑 Encerrando Posts Service...")


# ============================================================
# 🔹 FASTAPI APP
# ============================================================
app = FastAPI(
    title="Posts Service",
    description="Serviço de gerenciamento de posts",
    version="1.0.0",
    lifespan=lifespan
)


# ============================================================
# 🔹 ROTAS
# ============================================================
@app.post("/posts")
async def criar_post(post: PostCreate):
    global post_id_counter

    post_data = {
        "id": post_id_counter,
        "text": post.text,
        "user_id": post.user_id,
        "created_at": time.time(),
    }

    posts_db[post_id_counter] = post_data
    post_id_counter += 1

    POST_CREATIONS.inc()

    return post_data


@app.get("/posts")
async def listar_posts():
    POST_VIEWS.inc()
    return list(posts_db.values())


@app.get("/posts/{post_id}")
async def get_post(post_id: int):
    post = posts_db.get(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post não encontrado")

    POST_VIEWS.inc()
    return post


@app.get("/posts/usuario/{user_id}")
async def get_posts_usuario(user_id: int):
    user_posts = [p for p in posts_db.values() if p["user_id"] == user_id]
    POST_VIEWS.inc()
    return user_posts


@app.get("/health")
async def health():
    return {"status": "healthy"}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ============================================================
# 🔹 EXECUÇÃO (LOCAL)
# ============================================================
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8002)
