from fastapi import FastAPI, HTTPException
from fastapi.responses import Response, JSONResponse
from pydantic import BaseModel

import requests
import json
import time
import logging

from circuitbreaker import circuit
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST

from confluent_kafka import Producer
from kafka import KafkaProducer, KafkaConsumer
from kafka.errors import NoBrokersAvailable
from kafka.admin import KafkaAdminClient, NewTopic

import consul
from contextlib import asynccontextmanager

# ============================================================
# 🔹 LOG
# ============================================================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api-gateway")

# ============================================================
# 🔹 MÉTRICAS PROMETHEUS
# ============================================================
REQUEST_COUNT = Counter(
    "requests_total",
    "Total HTTP Requests",
    ["method", "endpoint", "status_code"]
)

REQUEST_LATENCY = Histogram(
    "request_latency_seconds",
    "Request latency",
    ["method", "endpoint"]
)

# ============================================================
# 🔹 CONFIG / PRODUTOR KAFKA (confluent_kafka)
# ============================================================
kafka_config = {
    "bootstrap.servers": "kafka:29092"
}
kafka_producer = Producer(kafka_config)

# ============================================================
# 🔹 MODELOS Pydantic
# ============================================================
class UserCreate(BaseModel):
    username: str
    password: str


class UserLogin(BaseModel):
    username: str
    password: str


class PostCreate(BaseModel):
    text: str
    user_id: int


# ============================================================
# 🔹 FUNÇÕES DE INFRA — CONSUL
# ============================================================
def wait_for_consul() -> bool:
    max_retries = 30

    for attempt in range(max_retries):
        try:
            consul_client = consul.Consul(host="consul", port=8500)
            consul_client.agent.self()
            logger.info("Consul disponível.")
            return True
        except Exception as e:
            logger.warning(
                f"Consul não disponível, tentativa {attempt + 1}/{max_retries}: {e}"
            )
            time.sleep(2)

    logger.error("Consul não ficou disponível a tempo.")
    return False


# ============================================================
# 🔹 FUNÇÕES DE INFRA — KAFKA
# ============================================================
def create_kafka_topics(bootstrap_servers: str) -> None:
    try:
        admin_client = KafkaAdminClient(
            bootstrap_servers=[bootstrap_servers],
            client_id="soa_api_gateway",
        )

        topic_list = [
            NewTopic(
                name="user-events",
                num_partitions=1,
                replication_factor=1,
                topic_configs={"retention.ms": "604800000"},  # 7 dias
            ),
            NewTopic(
                name="post-events",
                num_partitions=1,
                replication_factor=1,
                topic_configs={"retention.ms": "604800000"},
            ),
            NewTopic(
                name="service-logs",
                num_partitions=1,
                replication_factor=1,
                topic_configs={"retention.ms": "259200000"},  # 3 dias
            ),
        ]

        try:
            admin_client.create_topics(new_topics=topic_list, validate_only=False)
            logger.info("Tópicos Kafka criados.")
        except Exception as e:
            logger.info(f"Tópicos provavelmente já existem: {e}")

        admin_client.close()

    except Exception as e:
        logger.warning(f"Erro ao criar tópicos Kafka: {e}")


def test_kafka_connection(bootstrap_servers: str) -> bool:
    try:
        test_topic = "health-check"
        test_message = {
            "service": "api-gateway",
            "timestamp": time.time(),
            "status": "healthy",
        }

        producer = KafkaProducer(
            bootstrap_servers=[bootstrap_servers],
            value_serializer=lambda v: json.dumps(v).encode("utf-8"),
            retries=3,
            request_timeout_ms=10000,
        )

        future = producer.send(test_topic, value=test_message)
        producer.flush(timeout=10)

        try:
            future.get(timeout=10)
            logger.info("Teste de produção Kafka: OK")
        except Exception as e:
            logger.warning(f"Teste de produção Kafka falhou: {e}")
            producer.close()
            return False

        producer.close()

        consumer = KafkaConsumer(
            test_topic,
            bootstrap_servers=[bootstrap_servers],
            auto_offset_reset="earliest",
            enable_auto_commit=False,
            consumer_timeout_ms=5000,
        )

        message_count = 0
        for _ in consumer:
            message_count += 1
            break

        consumer.close()

        if message_count > 0:
            logger.info("Teste de conexão Kafka completo: OK")
            return True
        else:
            logger.warning("Nenhuma mensagem lida no teste Kafka.")
            return False

    except Exception as e:
        logger.warning(f"Teste de conexão Kafka falhou: {e}")
        return False


def wait_for_kafka() -> bool:
    max_retries = 30
    bootstrap_servers = "kafka:29092"

    logger.info("Aguardando Kafka ficar disponível...")

    for attempt in range(max_retries):
        try:
            consumer = KafkaConsumer(
                bootstrap_servers=[bootstrap_servers],
                request_timeout_ms=10000,
                session_timeout_ms=10000,
                retry_backoff_ms=500,
                api_version_auto_timeout_ms=30000,
            )

            topics = consumer.topics()
            logger.info(f"Kafka disponível. Tópicos atuais: {topics}")
            consumer.close()

            create_kafka_topics(bootstrap_servers)

            if test_kafka_connection(bootstrap_servers):
                logger.info("Kafka operacional.")
                return True

        except NoBrokersAvailable as e:
            logger.warning(
                f"Kafka não disponível, tentativa {attempt + 1}/{max_retries}: {e}"
            )
            time.sleep(3)
        except Exception as e:
            logger.warning(
                f"Erro ao conectar com Kafka, tentativa {attempt + 1}/{max_retries}: {e}"
            )
            time.sleep(3)

    logger.error("Kafka não ficou disponível a tempo.")
    return False


# ============================================================
# 🔹 LIFESPAN FASTAPI
# ============================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Iniciando API Gateway...")
    wait_for_consul()
    wait_for_kafka()
    logger.info("API Gateway iniciado com sucesso.")
    yield
    logger.info("Parando API Gateway...")


# ============================================================
# 🔹 APP FASTAPI
# ============================================================
app = FastAPI(title="API Gateway", lifespan=lifespan)

# Cliente Consul compartilhado
consul_client = consul.Consul(host="consul", port=8500)


# ============================================================
# 🔹 SERVICE DISCOVERY
# ============================================================
def get_service_url(service_name: str) -> str | None:
    try:
        _, services = consul_client.catalog.service(service_name)
        if services:
            service = services[0]
            address = service.get("ServiceAddress") or service.get("Address")
            port = service.get("ServicePort")
            if address and port:
                return f"http://{address}:{port}"
        return None
    except Exception as e:
        logger.error(f"Erro no service discovery ({service_name}): {e}")
        return None


# ============================================================
# 🔹 CHAMADA AOS SERVIÇOS (COM CIRCUIT BREAKER)
# ============================================================
@circuit(failure_threshold=5, expected_exception=HTTPException)
def call_service(
    service_name: str,
    method: str,
    endpoint: str,
    **kwargs
) -> requests.Response:
    start_time = time.time()

    service_url = get_service_url(service_name)
    if not service_url:
        raise HTTPException(status_code=503, detail=f"Service {service_name} unavailable")

    url = f"{service_url}{endpoint}"
    method_upper = method.upper()

    try:
        if method_upper == "GET":
            response = requests.get(url, **kwargs)
        elif method_upper == "POST":
            response = requests.post(url, **kwargs)
        elif method_upper == "PUT":
            response = requests.put(url, **kwargs)
        elif method_upper == "DELETE":
            response = requests.delete(url, **kwargs)
        else:
            raise HTTPException(status_code=400, detail="Method not supported")

        # Métricas
        elapsed = time.time() - start_time
        REQUEST_COUNT.labels(
            method=method_upper,
            endpoint=endpoint,
            status_code=str(response.status_code),
        ).inc()
        REQUEST_LATENCY.labels(
            method=method_upper,
            endpoint=endpoint,
        ).observe(elapsed)

        return response

    except requests.exceptions.RequestException as e:
        logger.error(f"Erro chamando {service_name}: {e}")
        raise HTTPException(status_code=503, detail=f"Service {service_name} error")


# ============================================================
# 🔹 CALLBACK PRODUCER KAFKA
# ============================================================
def kafka_delivery_report(err, msg):
    if err is not None:
        logger.error(f"Falha ao enviar mensagem Kafka: {err}")
    else:
        logger.info(f"Mensagem entregue em {msg.topic()} [{msg.partition()}]")


# ============================================================
# 🔹 ROTAS USUÁRIOS
# ============================================================
@app.post("/usuarios/registrar")
async def registrar_usuario(user: UserCreate):
    response = call_service(
        "usuarios-service", "POST", "/usuarios/registrar", json=user.dict()
    )

    # Aceitar 200 ou 201 como sucesso
    if response.status_code in (200, 201):
        kafka_producer.produce(
            "user-events",
            key=user.username.encode("utf-8"),
            value=json.dumps(
                {
                    "event_type": "USER_REGISTERED",
                    "username": user.username,
                    "timestamp": time.time(),
                }
            ).encode("utf-8"),
            callback=kafka_delivery_report,
        )
        kafka_producer.poll(0)

    return JSONResponse(
        content=response.json(),
        status_code=response.status_code,
    )


@app.post("/usuarios/login")
async def login_usuario(login: UserLogin):
    response = call_service(
        "usuarios-service", "POST", "/usuarios/login", json=login.dict()
    )
    return JSONResponse(content=response.json(), status_code=response.status_code)


@app.get("/usuarios/{user_id}")
async def get_usuario(user_id: int):
    response = call_service(
        "usuarios-service", "GET", f"/usuarios/{user_id}"
    )
    return JSONResponse(content=response.json(), status_code=response.status_code)


# ============================================================
# 🔹 ROTAS POSTS
# ============================================================
@app.post("/posts")
async def criar_post(post: PostCreate):
    response = call_service(
        "posts-service", "POST", "/posts", json=post.dict()
    )

    if response.status_code in (200, 201):
        kafka_producer.produce(
            "post-events",
            key=str(post.user_id).encode("utf-8"),
            value=json.dumps(
                {
                    "event_type": "POST_CREATED",
                    "user_id": post.user_id,
                    "timestamp": time.time(),
                }
            ).encode("utf-8"),
            callback=kafka_delivery_report,
        )
        kafka_producer.poll(0)

    return JSONResponse(content=response.json(), status_code=response.status_code)


@app.get("/posts")
async def listar_posts():
    response = call_service("posts-service", "GET", "/posts")
    return JSONResponse(content=response.json(), status_code=response.status_code)


@app.get("/posts/{post_id}")
async def get_post(post_id: int):
    response = call_service("posts-service", "GET", f"/posts/{post_id}")
    return JSONResponse(content=response.json(), status_code=response.status_code)


@app.get("/usuarios/{user_id}/posts")
async def get_posts_usuario(user_id: int):
    response = call_service("posts-service", "GET", f"/posts/usuario/{user_id}")
    return JSONResponse(content=response.json(), status_code=response.status_code)


# ============================================================
# 🔹 METRICS & HEALTH
# ============================================================
@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
async def health():
    return {"status": "healthy"}


# ============================================================
# 🔹 MAIN (LOCAL)
# ============================================================
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
