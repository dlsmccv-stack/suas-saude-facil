from datetime import date, datetime
import json
import re
from typing import List, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

import database
import farmacia_schemas
import models

router = APIRouter()


def _calcular_idade_anos(data_nascimento: Optional[date]) -> Optional[float]:
    if not data_nascimento:
        return None
    if isinstance(data_nascimento, datetime):
        data_nasc = data_nascimento.date()
    else:
        data_nasc = data_nascimento
    hoje = date.today()
    dias = (hoje - data_nasc).days
    return max(dias / 365.25, 0.0)


def _avaliar_seguranca_prescricao(
    payload: farmacia_schemas.ConferenciaPrescricaoRequest,
    db: Session,
):
    alertas = []
    alergias_set = {a.strip().lower() for a in (payload.alergias_informadas or []) if a and a.strip()}
    meds_ativos_set = {m.strip().lower() for m in (payload.medicamentos_ativos or []) if m and m.strip()}

    idade_anos = payload.idade_anos
    peso_kg = payload.peso_kg

    if payload.cidadao_id:
        cidadao = (
            db.query(models.CidadaoPerfil)
            .filter(models.CidadaoPerfil.id == payload.cidadao_id)
            .first()
        )
        if cidadao:
            if idade_anos is None:
                idade_anos = _calcular_idade_anos(getattr(cidadao, "data_nascimento", None))
            if peso_kg is None:
                peso_kg = getattr(cidadao, "peso_kg", None)

            if cidadao.alergias:
                for parte in re.split(r"[,;/|]+", cidadao.alergias):
                    if parte.strip():
                        alergias_set.add(parte.strip().lower())
            for m in getattr(cidadao, "medicamentos", []) or []:
                if getattr(m, "nome_medicamento", None):
                    meds_ativos_set.add(m.nome_medicamento.strip().lower())
            for auto in getattr(cidadao, "automedicacoes", []) or []:
                if getattr(auto, "nome_medicamento", None):
                    meds_ativos_set.add(auto.nome_medicamento.strip().lower())

    med_nome = (payload.medicamento_nome or "").strip()
    med_lower = med_nome.lower()
    unidade = (payload.unidade_dose or "").strip().lower()
    dose = payload.dose_numerica

    # Tenta extrair valor e unidade da posologia caso dose_numerica não venha explícita
    if dose is None and payload.posologia:
        match = re.search(
            r"(\d+(?:[.,]\d+)?)\s*(ml|mls|mililitro|mililitros|mg|gotas|comp|comprimido)",
            payload.posologia.lower(),
        )
        if match:
            dose = float(match.group(1).replace(",", "."))
            unidade = match.group(2)

    # 1. Alerta crítico de alergia
    if any(alergia in med_lower for alergia in alergias_set):
        alertas.append({
            "codigo": "ALERGIA_REGISTRADA",
            "severidade": "VERMELHO",
            "mensagem": f"Possível coincidência com alergia registrada para '{med_nome}'. Conferir antes da dispensação.",
            "exige_acao_obrigatoria": True,
        })

    # 2. Alerta volumétrico / pediátrico (ex.: solução oral em volume elevado para criança/lactente)
    if idade_anos is not None and idade_anos < 12.0:
        if unidade in {"ml", "mls", "mililitro", "mililitros"} and dose is not None and dose > 5.0:
            alertas.append({
                "codigo": "DOSE_VOLUMETRICA_PEDIATRICA_ALTA",
                "severidade": "VERMELHO",
                "mensagem": (
                    f"Dose volumétrica elevada ({dose} {payload.unidade_dose}) para paciente pediátrico "
                    f"({idade_anos:.1f} anos). Validar prescrição, concentração e cálculo por peso com o prescritor."
                ),
                "exige_acao_obrigatoria": True,
            })
        elif peso_kg is None:
            alertas.append({
                "codigo": "PESO_PEDIATRICO_NAO_INFORMADO",
                "severidade": "AMARELO",
                "mensagem": "Paciente pediátrico sem peso (kg) informado para conferência de dose por kg.",
                "exige_acao_obrigatoria": False,
            })

    # 3. Duplicidade / polifarmácia
    if med_lower in meds_ativos_set:
        alertas.append({
            "codigo": "DUPLICIDADE_TERAPEUTICA",
            "severidade": "AMARELO",
            "mensagem": f"'{med_nome}' já consta no histórico de medicamentos/uso ativo do paciente.",
            "exige_acao_obrigatoria": False,
        })

    if len(meds_ativos_set) >= 4:
        alertas.append({
            "codigo": "POLIFARMACIA_ATENCAO",
            "severidade": "AMARELO",
            "mensagem": "Paciente com 4 ou mais medicamentos ativos registrados. Avaliar interações e adesão.",
            "exige_acao_obrigatoria": False,
        })

    if not alertas:
        alertas.append({
            "codigo": "CONFERENCIA_INICIAL_OK",
            "severidade": "VERDE",
            "mensagem": "Nenhuma divergência automática detectada. Prosseguir com a conferência farmacêutica padrão.",
            "exige_acao_obrigatoria": False,
        })

    if any(a["severidade"] == "VERMELHO" for a in alertas):
        severidade_geral = "VERMELHO"
        pode_dispensar = False
        recomendacao = "Pausar dispensação, confirmar dose/concentração com o prescritor e registrar justificativa."
    elif any(a["severidade"] == "AMARELO" for a in alertas):
        severidade_geral = "AMARELO"
        pode_dispensar = True
        recomendacao = "Revisar histórico/polifarmácia e registrar observação farmacêutica."
    else:
        severidade_geral = "VERDE"
        pode_dispensar = True
        recomendacao = "Liberado para conferência farmacêutica de rotina."

    return severidade_geral, pode_dispensar, alertas, recomendacao


@router.post(
    "/",
    response_model=farmacia_schemas.MedicamentoResponse,
    summary="Registar receita ou prescrição de medicamento",
    description="Regista uma prescrição, definindo se é fornecida gratuitamente pelo SUS (retirada por QR Code) ou se requer compra com desconto na rede particular.",
)
def criar_medicamento(
    medicamento: farmacia_schemas.MedicamentoCreate,
    db: Session = Depends(database.get_db),
):
    if getattr(medicamento, "fornecido_pelo_sus", True):
        qr_token = f"QR-SUS-PHARM-{uuid.uuid4().hex[:8].upper()}"
    else:
        qr_token = f"QR-DESC-PARCEIRO-{uuid.uuid4().hex[:8].upper()}"

    db_medicamento = models.MedicamentoItem(
        **medicamento.model_dump(),
        qr_code_token=qr_token,
        dispensado=False,
        data_dispensacao=None,
    )
    db.add(db_medicamento)
    db.commit()
    db.refresh(db_medicamento)
    return db_medicamento


@router.get(
    "/",
    response_model=List[farmacia_schemas.MedicamentoResponse],
    summary="Listar medicamentos registados",
    description="Retorna a lista de todos os registos e receitas de medicamentos cadastrados no sistema.",
)
def listar_medicamentos(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(database.get_db),
):
    return db.query(models.MedicamentoItem).offset(skip).limit(limit).all()


@router.post(
    "/dispensar/",
    summary="Dispensar medicamento (SUS ou Compra com Desconto) e Configurar Alarmes",
    description="Valida o QR Code, marca como dispensado/comprado, e ativa automaticamente os alarmes, horários e posologia no App do Cidadão.",
)
def dispensar_medicamento(
    payload: farmacia_schemas.MedicamentoDispensacaoQRCode,
    db: Session = Depends(database.get_db),
):
    db_medicamento = (
        db.query(models.MedicamentoItem)
        .filter(models.MedicamentoItem.qr_code_token == payload.qr_code_token)
        .first()
    )

    if not db_medicamento:
        raise HTTPException(status_code=404, detail="Token QR Code de farmácia/desconto não encontrado.")

    if db_medicamento.dispensado:
        raise HTTPException(status_code=400, detail="Este medicamento / receita já foi dispensado ou utilizado anteriormente.")

    db_medicamento.dispensado = True
    db_medicamento.data_dispensacao = datetime.utcnow()
    db.commit()
    db.refresh(db_medicamento)

    if hasattr(models, "MedicamentoCidadao") and db_medicamento.cidadao_id:
        novo_alarme_cidadao = models.MedicamentoCidadao(
            cidadao_id=db_medicamento.cidadao_id,
            nome_medicamento=db_medicamento.medicamento_nome,
            tipo_presricao="Contínuo (Adquirido/Retirado)" if getattr(db_medicamento, "uso_continuo", False) else "Temporário / Emergência",
            horarios_alarme=getattr(db_medicamento, "horarios_alarme", "08:00, 20:00"),
        )
        db.add(novo_alarme_cidadao)
        db.commit()

    origem_atendimento = (
        "Farmácia do SUS (Retirada Gratuita por QR Code)"
        if getattr(db_medicamento, "fornecido_pelo_sus", True)
        else "Rede Particular Parceira (Compra com Desconto pelo App)"
    )

    return {
        "status": "Sucesso",
        "mensagem": f"Dispensação/Aquisição confirmada via {origem_atendimento}.",
        "medicamento": db_medicamento.medicamento_nome,
        "posologia_ativa": getattr(db_medicamento, "posologia", "Conforme orientação médica"),
        "alarme_configurado_no_app": "Ativado com sucesso! O despertador/campainha do telemóvel foi programado.",
    }


@router.post(
    "/comprar-com-desconto/",
    summary="Comprar Medicamento Particular com Desconto e Ativar Alarme",
    description="Processa a compra subsidiada de medicamentos que não são fornecidos pelo SUS, gerando o token de desconto e ativando os alarmes no App do Cidadão.",
)
def comprar_medicamento_com_desconto(
    medicamento: farmacia_schemas.MedicamentoCreate,
    db: Session = Depends(database.get_db),
):
    qr_token = f"QR-DESC-PARCEIRO-{uuid.uuid4().hex[:8].upper()}"

    db_medicamento = models.MedicamentoItem(
        **medicamento.model_dump(),
        fornecido_pelo_sus=False,
        qr_code_token=qr_token,
        dispensado=True,
        data_dispensacao=datetime.utcnow(),
    )
    db.add(db_medicamento)
    db.commit()
    db.refresh(db_medicamento)

    if hasattr(models, "MedicamentoCidadao") and db_medicamento.cidadao_id:
        novo_alarme = models.MedicamentoCidadao(
            cidadao_id=db_medicamento.cidadao_id,
            nome_medicamento=db_medicamento.medicamento_nome,
            tipo_presricao="Contínuo (Compra com Desconto)" if getattr(db_medicamento, "uso_continuo", False) else "Temporário / Emergência",
            horarios_alarme=getattr(db_medicamento, "horarios_alarme", "08:00, 20:00"),
        )
        db.add(novo_alarme)
        db.commit()

    return {
        "status": "Sucesso",
        "mensagem": "Compra com desconto subsidiado efetuada com sucesso na rede parceira!",
        "medicamento": db_medicamento.medicamento_nome,
        "token_desconto": qr_token,
        "posologia_ativa": db_medicamento.posologia,
        "alarme_configurado_no_app": "Ativado! O despertador/campainha do telemóvel foi programado com base na receita médica.",
    }


@router.post(
    "/conferir-prescricao/",
    response_model=farmacia_schemas.ConferenciaPrescricaoResponse,
    summary="Analisar prescrição antes da dispensação (Segurança do Paciente e Farmacovigilância)",
)
def conferir_prescricao_farmaceutica(
    payload: farmacia_schemas.ConferenciaPrescricaoRequest,
    db: Session = Depends(database.get_db),
):
    severidade, pode_dispensar, alertas, recomendacao = _avaliar_seguranca_prescricao(payload, db)

    log = models.ConferenciaFarmaceuticaLog(
        medicamento_item_id=payload.medicamento_item_id,
        cidadao_id=payload.cidadao_id,
        qr_code_token=payload.qr_code_token,
        medicamento_nome=payload.medicamento_nome,
        dosagem_ou_dose=f"{payload.dose_numerica} {payload.unidade_dose}" if payload.dose_numerica else payload.unidade_dose,
        posologia=payload.posologia,
        severidade_geral=severidade,
        alertas_json=json.dumps(alertas, ensure_ascii=False),
        status_conferencia="PENDENTE_REVISAO",
    )
    db.add(log)
    db.commit()
    db.refresh(log)

    return {
        "conferencia_id": log.id,
        "severidade_geral": severidade,
        "pode_dispensar_sem_ressalva": pode_dispensar,
        "alertas": alertas,
        "recomendacao_clinica": recomendacao,
    }


@router.post(
    "/conferir-prescricao/resolver",
    summary="Registrar decisão do farmacêutico (Aprovar após revisão ou Pausar para contato com prescritor)",
)
def resolver_conferencia_farmaceutica(
    payload: farmacia_schemas.ResolucaoConferenciaRequest,
    db: Session = Depends(database.get_db),
):
    log = (
        db.query(models.ConferenciaFarmaceuticaLog)
        .filter(models.ConferenciaFarmaceuticaLog.id == payload.conferencia_id)
        .first()
    )
    if not log:
        raise HTTPException(status_code=404, detail="Registro de conferência farmacêutica não encontrado.")

    acao_normalizada = payload.acao.strip().upper()
    if acao_normalizada not in {"APROVAR", "PAUSAR_CONTATO_PRESCRITOR"}:
        raise HTTPException(
            status_code=400,
            detail="Ação inválida. Use 'APROVAR' ou 'PAUSAR_CONTATO_PRESCRITOR'.",
        )

    log.status_conferencia = "APROVADA" if acao_normalizada == "APROVAR" else "PAUSADA_CONTATO_PRESCRITOR"
    log.farmaceutico_crf = payload.farmaceutico_crf.strip()
    log.justificativa_clinica = payload.justificativa_clinica.strip()
    log.atualizado_em = datetime.utcnow()

    fhir_payload = {
        "resourceType": "MedicationDispense",
        "status": "completed" if log.status_conferencia == "APROVADA" else "on-hold",
        "medicationCodeableConcept": {"text": log.medicamento_nome},
        "performer": [{"actor": {"identifier": {"value": log.farmaceutico_crf}}}],
        "note": [{"text": f"[{log.status_conferencia}] {log.justificativa_clinica}"}],
    }
    log.fhir_medication_dispense_json = json.dumps(fhir_payload, ensure_ascii=False)

    db.commit()
    db.refresh(log)

    return {
        "status": "Sucesso",
        "conferencia_id": log.id,
        "status_conferencia": log.status_conferencia,
        "farmaceutico_crf": log.farmaceutico_crf,
        "justificativa_clinica": log.justificativa_clinica,
        "fhir_medication_dispense": fhir_payload,
    }
