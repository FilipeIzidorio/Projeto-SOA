from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

import consul
import bcrypt
import json
from typing import Dict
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
logger = logging.getLogger("usuarios-service")

# ============================================================
# 🔹 BANCO DE DADOS SIMPLES (EM MEMÓRIA)
# ============================================================
users_db: Dict[int, dict] = {}
user_id_counter = 1

# ============================================================
# 🔹 MÉTRICAS PROMETHEUS
# ============================================================
USER_REGISTRATIONS = Counter(
    'user_registrations_total',
    'Total de usuários registrados'
)

USER_LOGINS = Counter(
    'user_logins_total',
    'Total de logins de usuários',
    ['status']
)


# ============================================================
# 🔹 MODELOS Pydantic
# ============================================================
class UserCreate(BaseModel):
    username: str
    password: str


class UserLogin(BaseModel):
    username: str
    password: str


# ============================================================
# 🔹 REGISTRO NO CONSUL
# ============================================================
def register_service():
    try:
        consul_client = consul.Consul(host='consul', port=8500)

        services = consul_client.agent.services()
        if 'usuarios-service-1' in services:
            consul_client.agent.service.deregister('usuarios-service-1')

        consul_client.agent.service.register(
            name='usuarios-service',
            service_id='usuarios-service-1',
            address='usuarios-service',
            port=8001,
            tags=['soa', 'usuarios', 'rest'],
            check=consul.Check.http(
                url='http://usuarios-service:8001/health',
                interval='10s',
                timeout='5s',
                deregister='30s'
            )
        )
        logger.info("Serviço registrado no Consul com sucesso.")

    except Exception as e:
        logger.error(f"Erro ao registrar serviço no Consul: {e}")


# ============================================================
# 🔹 ESPERAR CONSUL
# ============================================================
def wait_for_consul():
    for attempt in range(30):
        try:
            consul.Consul(host='consul', port=8500).agent.self()
            logger.info("Consul disponível.")
            return True
        except Exception:
            logger.warning(f"Consul indisponível... tentativa {attempt + 1}/30")
            time.sleep(2)
    logger.error("Consul não respondeu a tempo.")
    return False


# ============================================================
# 🔹 ESPERAR KAFKA
# ============================================================
def wait_for_kafka():
    from kafka import KafkaConsumer
    from kafka.errors import NoBrokersAvailable

    logger.info("Aguardando Kafka...")

    for attempt in range(30):
        try:
            consumer = KafkaConsumer(
                bootstrap_servers="kafka:29092",
                request_timeout_ms=8000
            )
            consumer.topics()
            logger.info("Kafka disponível.")
            consumer.close()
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
# 🔹 CONSUMIDOR KAFKA
# ============================================================
def kafka_consumer():
    try:
        consumer = Consumer({
            'bootstrap.servers': 'kafka:29092',
            'group.id': 'usuarios-service-consumer',
            'auto.offset.reset': 'earliest'
        })

        consumer.subscribe(['user-events'])
        logger.info("Consumidor Kafka iniciado.")

        while True:
            msg = consumer.poll(1.0)

            if msg is None:
                continue

            if msg.error():
                logger.error(f"Erro no consumidor: {msg.error()}")
                continue

            try:
                event = json.loads(msg.value().decode())
                logger.info(f"Evento recebido: {event}")
            except Exception as e:
                logger.error(f"Erro ao decodificar evento Kafka: {e}")

    except Exception as e:
        logger.error(f"Falha no consumidor Kafka: {e}")


# ============================================================
# 🔹 LIFESPAN DO FASTAPI (INICIALIZAÇÃO DO SERVIÇO)
# ============================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🔧 Iniciando Serviço de Usuários...")

    logger.info("⏳ Aguardando dependências (Consul, Kafka)...")
    wait_for_consul()
    wait_for_kafka()
    register_service()

    kafka_thread = threading.Thread(target=kafka_consumer, daemon=True)
    kafka_thread.start()

    logger.info("✅ Serviço de Usuários iniciado com sucesso.")
    yield
    logger.info("🛑 Encerrando Serviço de Usuários...")


# ============================================================
# 🔹 APLICAÇÃO FASTAPI
# ============================================================
app = FastAPI(
    title="Usuarios Service",
    description="Serviço de gerenciamento de usuários",
    version="1.0.0",
    lifespan=lifespan
)


# ============================================================
# 🔹 ROTAS
# ============================================================
@app.post("/usuarios/registrar")
async def registrar_usuario(user: UserCreate):
    global user_id_counter

    # Verificar se já existe
    if any(u['username'] == user.username for u in users_db.values()):
        raise HTTPException(status_code=400, detail="Usuário já existe")

    hashed_password = bcrypt.hashpw(user.password.encode(), bcrypt.gensalt()).decode()

    users_db[user_id_counter] = {
        "id": user_id_counter,
        "username": user.username,
        "password_hash": hashed_password
    }

    USER_REGISTRATIONS.inc()
    user_id_counter += 1

    return {
        "message": "Usuário registrado com sucesso",
        "id": user_id_counter - 1,
        "username": user.username
    }


@app.post("/usuarios/login")
async def login_usuario(login: UserLogin):
    # Encontrar usuário
    user = next((u for u in users_db.values() if u['username'] == login.username), None)

    if not user:
        USER_LOGINS.labels(status="user_not_found").inc()
        raise HTTPException(status_code=401, detail="Credenciais inválidas")

    if bcrypt.checkpw(login.password.encode(), user['password_hash'].encode()):
        USER_LOGINS.labels(status="success").inc()
        return {"message": "Login bem-sucedido", "user_id": user["id"]}

    USER_LOGINS.labels(status="invalid_password").inc()
    raise HTTPException(status_code=401, detail="Credenciais inválidas")


@app.get("/usuarios/{user_id}")
async def obter_usuario(user_id: int):
    user = users_db.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")

    return {"id": user["id"], "username": user["username"]}


@app.get("/health")
async def health():
    return {"status": "healthy"}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ============================================================
# 🔹 EXECUÇÃO LOCAL
# ============================================================
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8001)
