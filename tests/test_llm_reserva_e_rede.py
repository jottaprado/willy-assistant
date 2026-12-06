"""
O LLM tem modelo de reserva em toda etapa, e um comando ditado não se perde quando a rede cai.

- Só o prompt de agente tinha reserva. Com o Coder (qwen, em preview na Groq) fora do ar, todo
  refino, transformar, ata e ação falhava.
- Num transformar ou numa ação, rede caída, 429 ou 5xx viravam "Não transformei"/"Não executei"
  e o áudio era descartado: um comando longo ditado no Ctrl+Alt+T se perdia.
- O texto do Qwen podia vir com <thinking>…</thinking>, ou só com o fechamento, e era colado.
"""

import unittest
from unittest.mock import MagicMock, patch

import groq
import httpx

from core import modelos_llm
from core.actions import ActionManager
from core.groq_service import FalhaDoLLM, GroqService
from core.pipeline import PipelineContext
from tests.test_fila_audio_falho import _Pipeline
from tests.test_groq_service import _http, _resposta
from tests.test_velocidade_medida import _wav


def _sem_rede():
    return groq.APIConnectionError(request=httpx.Request("POST", "https://api.groq.com"))


def _servico(efeitos, modelo=modelos_llm.CODER):
    servico = GroqService(api_key="gsk_teste", llm_model=modelo)
    cliente = MagicMock()
    cliente.with_options.return_value = cliente
    cliente.chat.completions.create.side_effect = efeitos
    servico._client = cliente
    return servico, cliente


def _modelos(cliente):
    return [c.kwargs["model"] for c in cliente.chat.completions.create.call_args_list]


class TestRaciocinioForaDoTexto(unittest.TestCase):
    def test_tag_citada_e_texto(self):
        # Um texto que explicava a tag (ou um XML transformado) perdia tudo o que vinha antes dela.
        for conteudo in ("Use a tag `</think>` para fechar o raciocínio.",
                         'O parser procura "</think>" no texto.',
                         "O parser procura '</think>' no texto.",
                         "Feche com “</thinking>” e siga.",
                         "```xml\n<resposta>ok</think>\n```",
                         "Use `<think>` e `</think>` para marcar o raciocínio.",
                         "Exemplo:\n```\n<think>rascunho</think>\n```\nFim."):
            with self.subTest(conteudo=conteudo):
                self.assertEqual(conteudo, modelos_llm.texto_sem_raciocinio(conteudo))

    def test_raciocinio_de_verdade_sai_mesmo_com_tag_citada_depois(self):
        for conteudo, esperado in (("pensei bastante</think>Resposta: use `</think>` no fim.",
                                    "Resposta: use `</think>` no fim."),
                                   ("<think>rascunho</think>Texto com `</think>` citado.",
                                    "Texto com `</think>` citado."),
                                   ("<think>a</think>Diga \"<think>\" em voz alta.",
                                    "Diga \"<think>\" em voz alta."),
                                   # Aspa de um lado só não é citação (achado do juiz do 7A).
                                   ('pensei no pedido "traduza"</think>Final', "Final"),
                                   ("ok, vou responder</think>'Final'", "'Final'"),
                                   # Aspas retas dos dois lados, mas de duas citações (2º juiz do 7A).
                                   ('pensei em "bom dia"</think>"Good morning"', '"Good morning"'),
                                   ("pensei em 'bom dia'</think>'Good morning'", "'Good morning'"),
                                   ("pensei em “bom dia”</think>“Good morning”", "“Good morning”")):
            with self.subTest(conteudo=conteudo):
                self.assertEqual(esperado, modelos_llm.texto_sem_raciocinio(conteudo))

    def test_thinking_e_fechamento_sem_abertura(self):
        for conteudo, esperado in (("<thinking>planejar</thinking>Texto final.", "Texto final."),
                                   ("vou pensar nisso primeiro</think>\nTexto final.", "Texto final."),
                                   ("passo 1, passo 2</thinking> Texto final.", "Texto final."),
                                   ("<think>a</think>Texto <b>com tag</b>.", "Texto <b>com tag</b>."),
                                   # O bloco no meio: o fechamento órfão não pode levar o texto de antes.
                                   ("Antes. <thinking>rascunho</thinking>Depois.", "Antes. Depois.")):
            with self.subTest(conteudo=conteudo):
                self.assertEqual(esperado, modelos_llm.texto_sem_raciocinio(conteudo))


class TestOrdemDeTentativa(unittest.TestCase):
    def test_escolhido_depois_as_reservas_sem_repetir(self):
        self.assertEqual([modelos_llm.CODER, modelos_llm.SMART, modelos_llm.FLASH],
                         modelos_llm.ordem_de_tentativa(modelos_llm.CODER))
        self.assertEqual([modelos_llm.SMART, modelos_llm.FLASH], modelos_llm.ordem_de_tentativa(modelos_llm.SMART))
        self.assertEqual([modelos_llm.CODER, modelos_llm.SMART, modelos_llm.FLASH],
                         modelos_llm.ordem_de_tentativa("gemma2-9b-it"))  # desligado: o substituto

    def test_servico_normaliza_o_modelo(self):
        servico = GroqService(api_key="", llm_model="llama-3.3-70b-versatile")
        self.assertEqual(modelos_llm.SMART, servico.llm_model)
        servico.set_llm_model("gemma2-9b-it")
        self.assertEqual(modelos_llm.CODER, servico.llm_model)


class TestCompletarComReserva(unittest.TestCase):
    def test_modelo_que_recusa_passa_para_o_proximo(self):
        servico, cliente = _servico([_http(groq.NotFoundError, 404), _resposta("ok")])
        self.assertEqual("ok", servico.completar_com_reserva(cliente, [], 0.0, 10, 1))
        self.assertEqual([modelos_llm.CODER, modelos_llm.SMART], _modelos(cliente))
        cliente.with_options.assert_called_with(max_retries=0)

    def test_429_e_5xx_tambem_passam_para_o_proximo(self):
        for erro in (_http(groq.RateLimitError, 429), _http(groq.InternalServerError, 503)):
            with self.subTest(erro=type(erro).__name__):
                servico, cliente = _servico([erro, _resposta("ok")])
                self.assertEqual("ok", servico.completar_com_reserva(cliente, [], 0.0, 10, 1))

    def test_rede_caida_nao_troca_de_modelo(self):
        servico, cliente = _servico([_sem_rede(), _resposta("ok")])
        with self.assertRaises(groq.APIConnectionError):
            servico.completar_com_reserva(cliente, [], 0.0, 10, 1)
        self.assertEqual([modelos_llm.CODER], _modelos(cliente))

    def test_todos_recusam_sobe_o_ultimo(self):
        servico, cliente = _servico([_http(groq.NotFoundError, 404)] * 3)
        with self.assertRaises(groq.NotFoundError):
            servico.completar_com_reserva(cliente, [], 0.0, 10, 1)
        self.assertEqual(3, len(_modelos(cliente)))

    def test_todos_recusam_e_um_foi_por_limite_sobe_o_limite(self):
        # Achado do juiz do 7A: 429 no escolhido e 404 nos outros subia o 404, a falha virava
        # recusa e o reenvio saía da fila. Com o 429, ela passa.
        for erros in ([_http(groq.RateLimitError, 429), _http(groq.NotFoundError, 404), _http(groq.BadRequestError, 400)],
                      [_http(groq.NotFoundError, 404), _http(groq.InternalServerError, 503), _http(groq.NotFoundError, 404)]):
            with self.subTest(erros=[type(e).__name__ for e in erros]):
                servico, cliente = _servico(erros)
                with self.assertRaises((groq.RateLimitError, groq.InternalServerError)) as falha:
                    servico.completar_com_reserva(cliente, [], 0.0, 10, 1)
                self.assertTrue(FalhaDoLLM("refino", "", falha.exception).transitoria)


class TestEtapasComReserva(unittest.TestCase):
    TEXTO = "isso aqui é um texto ditado comprido o bastante para refinar"

    def test_refino_ata_transformar_e_acao_usam_a_reserva(self):
        chamadas = {
            "refino": lambda s: s.refine_text(self.TEXTO, estrito=True),
            "ata": lambda s: s.summarize_meeting(self.TEXTO, estrito=True),
            "transformar": lambda s: s.transform_text("seleção", "traduza", estrito=True),
            "acao": lambda s: ActionManager.process_action("explique o que é um mutex", s),
        }
        for etapa, chamar in chamadas.items():
            with self.subTest(etapa=etapa):
                servico, cliente = _servico([_http(groq.NotFoundError, 404), _resposta("Resposta do Smart, comprida.")])
                self.assertIn("Resposta do Smart", chamar(servico))
                self.assertEqual([modelos_llm.CODER, modelos_llm.SMART], _modelos(cliente))


class TestFalhaPassageiraNoComando(unittest.TestCase):
    def test_transformar_estrito_deixa_subir(self):
        for erro in (_sem_rede(), _http(groq.RateLimitError, 429), _http(groq.InternalServerError, 500)):
            with self.subTest(erro=type(erro).__name__), patch("core.groq_service.time.sleep"):
                servico, _ = _servico(erro)
                with self.assertRaises(type(erro)):
                    servico.transform_text("seleção", "traduza", estrito=True)

    def test_acao_deixa_subir_a_passageira_e_engole_o_resto(self):
        servico, _ = _servico([_sem_rede()])
        with self.assertRaises(groq.APIConnectionError):
            ActionManager.process_action("explique o que é um mutex", servico)
        servico, _ = _servico([_http(groq.BadRequestError, 400)] * 3)
        self.assertIsNone(ActionManager.process_action("explique o que é um mutex", servico))

    def test_refino_continua_com_a_fala_crua(self):
        servico, _ = _servico([_sem_rede()])
        with self.assertRaises(FalhaDoLLM) as ctx:
            servico.refine_text(TestEtapasComReserva.TEXTO, estrito=True)
        self.assertEqual(TestEtapasComReserva.TEXTO, ctx.exception.reserva)

    def test_generate_agent_prompt_preserva_erro_passageiro_quando_reserva_da_404(self):
        """AUD-030: Se o modelo escolhido dá 429/503 (ou o orçamento expira) e os de reserva dão 404,
        generate_agent_prompt não pode sobrescrever a causa passageira com 404 e descartar o áudio."""
        for erros in (
            [_http(groq.RateLimitError, 429), _http(groq.NotFoundError, 404), _http(groq.BadRequestError, 400)] * 3,
            [_http(groq.NotFoundError, 404), _http(groq.InternalServerError, 503), _http(groq.NotFoundError, 404)],
        ):
            with self.subTest(erros=[type(e).__name__ for e in erros[:3]]), patch("core.groq_service.time.sleep"):
                servico, _ = _servico(erros)
                with self.assertRaises((groq.RateLimitError, groq.InternalServerError)):
                    servico.generate_agent_prompt("crie um prompt de agente para testar", estrito=True)

        servico_orc, _ = _servico([_http(groq.NotFoundError, 404)])
        servico_orc.ORCAMENTO_PROMPT_S = 0.5
        with self.assertRaises(TimeoutError):
            servico_orc.generate_agent_prompt("crie um prompt de agente para testar", estrito=True)

    def test_acao_de_prompt_propaga_falha_transitoria_sem_engolir(self):
        """AUD-030: Na rota de prompt/missão de agente em ActionManager.process_action, uma falha
        transitória (429 seguido de 404, ou FalhaDoLLM com causa transitória) deve subir."""
        servico, _ = _servico([
            _http(groq.RateLimitError, 429),
            _http(groq.NotFoundError, 404),
            _http(groq.NotFoundError, 404),
        ] * 3)
        with patch("core.groq_service.time.sleep"), self.assertRaises(groq.RateLimitError):
            ActionManager.process_action("gere um prompt de agente para refatorar", servico, "código")

        servico_mock = MagicMock()
        servico_mock.client = MagicMock()
        servico_mock.generate_agent_prompt.side_effect = FalhaDoLLM(
            "prompt", "DEMANDA...", _http(groq.InternalServerError, 503)
        )
        with self.assertRaises(groq.InternalServerError):
            ActionManager.process_action("defina a missão do agente", servico_mock, "código")


class TestComandoGuardadoNaFila(_Pipeline):
    def _falar(self, fala, selecao="Contrato de 12 meses."):
        self.groq_service.transcribe.side_effect = None
        self.groq_service.transcribe.return_value = fala
        with patch.object(ActionManager, "get_selected_text", return_value=selecao):
            self.pipeline.process(PipelineContext(wav_bytes=_wav(2.0), modo="transcribe",
                                                  app_context=("code.exe", "editor", "general")))

    def test_transformar_sem_rede_guarda_o_audio_e_oferece_o_reenvio(self):
        self.groq_service.transform_text.side_effect = _sem_rede()
        self._falar("Willy, resuma este contrato")
        self.injector.paste_text.assert_not_called()
        self.assertEqual(1, len(self.fila))
        self.assertEqual("offline_retry", self.ui[-1][0])

    def test_acao_com_429_guarda_o_audio(self):
        with patch.object(ActionManager, "process_action", side_effect=_http(groq.RateLimitError, 429)):
            self._falar("Willy, explique o que é um mutex")
        self.injector.paste_text.assert_not_called()
        self.assertEqual(1, len(self.fila))
        self.assertIn("Limite", self.ui[-1][1])

    def test_acao_de_prompt_com_falha_transitoria_guarda_audio_novo_e_preserva_reenvio(self):
        """AUD-030: Comando 'Willy, crie um prompt de agente...' que falha por 429/5xx ou FalhaDoLLM
        transitória guarda o áudio na fila em ditado novo e não o apaga no reenvio."""
        self.groq_service.generate_agent_prompt.side_effect = FalhaDoLLM(
            "prompt", "DEMANDA...", _http(groq.RateLimitError, 429)
        )
        self._falar("Willy, crie um prompt de agente para revisar este contrato")
        self.injector.paste_text.assert_not_called()
        self.assertEqual(1, len(self.fila), "o áudio ditado deveria ter sido salvo na fila")
        self.assertEqual("offline_retry", self.ui[-1][0])

        # No reenvio, se continuar com falha transitória, o item NÃO pode ser apagado da fila
        (item,) = self.fila.itens()
        with patch.object(ActionManager, "get_selected_text", return_value="Contrato de 12 meses."):
            self.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="transcribe", is_retry=True, retry_path=item,
                app_context=("code.exe", "editor", "general"),
            ))
        self.assertEqual([item], self.fila.itens(), "o reenvio com falha transitória não pode apagar o áudio")


class TestAvisoFallback429(unittest.TestCase):
    def test_429_registra_fallback_por_thread_sem_vazar_entre_threads(self):
        import threading

        servico = GroqService(api_key="gsk_teste", llm_model=modelos_llm.SMART)
        barreira = threading.Barrier(2)
        resultados: dict[str, tuple[str, str] | None] = {}

        def _worker_a():
            cli_a = MagicMock()
            cli_a.with_options.return_value = cli_a
            cli_a.chat.completions.create.side_effect = [_http(groq.RateLimitError, 429), _resposta("Texto polido A.")]
            out = servico.completar_com_reserva(cli_a, [{"role": "user", "content": "texto a"}], 0.0, 64, 2.0)
            self.assertEqual("Texto polido A.", out)
            barreira.wait(timeout=5)
            resultados["a"] = servico.fallback_429_recente()

        def _worker_b():
            cli_b = MagicMock()
            cli_b.with_options.return_value = cli_b
            cli_b.chat.completions.create.side_effect = [_resposta("Texto polido B.")]
            out = servico.completar_com_reserva(cli_b, [{"role": "user", "content": "texto b"}], 0.0, 64, 2.0)
            self.assertEqual("Texto polido B.", out)
            barreira.wait(timeout=5)
            resultados["b"] = servico.fallback_429_recente()

        ta = threading.Thread(target=_worker_a)
        tb = threading.Thread(target=_worker_b)
        ta.start()
        tb.start()
        ta.join(timeout=5)
        tb.join(timeout=5)

        self.assertEqual((modelos_llm.SMART, modelos_llm.FLASH), resultados["a"])
        self.assertIsNone(resultados["b"])

    def test_recusa_para_coder_sem_429_nao_registra_fallback_429(self):
        servico, cliente = _servico(
            [
                _resposta("Desculpe, mas não posso ajudar com isso."),
                _resposta("Desculpe, mas não posso ajudar com isso."),
                _resposta("Lista técnica verificada com sucesso."),
            ],
            modelo=modelos_llm.SMART,
        )
        out = servico.completar_com_reserva(cliente, [{"role": "user", "content": "Verifique os logs do servidor."}], 0.0, 64, 2.0)
        self.assertEqual("Lista técnica verificada com sucesso.", out)
        self.assertIsNone(servico.fallback_429_recente())

    def test_traducao_multi_pedaco_preserva_fallback_429_de_pedaco_anterior(self):
        servico, _cliente = _servico(
            [
                _http(groq.RateLimitError, 429),
                _resposta("Primer bloque traducido."),
                _resposta("Segundo bloque traducido."),
            ],
            modelo=modelos_llm.SMART,
        )
        servico.PEDACO_DA_TRADUCAO = 40
        texto = "Primeira frase tecnica bem longa. Segunda frase tecnica tambem longa."
        saida = servico.translate_to_spanish(texto, estrito=True)
        self.assertIn("Primer bloque", saida)
        self.assertIn("Segundo bloque", saida)
        self.assertEqual((modelos_llm.SMART, modelos_llm.FLASH), servico.fallback_429_recente())

    def test_pipeline_mostra_aviso_verde_nas_cinco_etapas_em_fallback_429(self):
        cenarios = [
            ("transcribe", "refino normal com varias palavras tecnicas para testar", None, "Refinado no Flash."),
            ("translate_es", "texto tecnico longo para traduzir ao espanhol", None, "Texto tecnico en espanol."),
            ("meeting", "Decidimos revisar a arquitetura do servidor nesta semana.", None, "## Ata Executiva\n- Revisar arquitetura."),
            ("transform", "torne mais conciso", "Paragrafo de especificacao tecnica original.", "Especificacao concisa."),
            ("transcribe", "Willy, explique o erro de timeout na conexao", "Timeout ao conectar no banco.", "Verifique a porta e o firewall."),
        ]
        for modo, fala, selecao, resposta_flash in cenarios:
            with self.subTest(modo=modo, fala=fala[:25]):
                h = _Pipeline()
                h.setUp()
                self.addCleanup(h.tearDown)
                eventos = []
                h.pipeline.ui_notifier = lambda st, msg=None, _ev=eventos, **kw: _ev.append((st, msg, kw))
                svc, _ = _servico([_http(groq.RateLimitError, 429), _resposta(resposta_flash)], modelo=modelos_llm.SMART)
                h.groq_service = svc
                h.pipeline.groq_service = svc
                with patch.object(svc, "transcribe", return_value=fala), \
                        patch.object(ActionManager, "get_selected_text", return_value=selecao or ""):
                    res = h.pipeline.process(PipelineContext(
                        wav_bytes=_wav(2.0), modo=modo, selected_text=selecao,
                        app_context=("code.exe", "editor", "general"),
                    ))
                self.assertTrue(res.success)
                h.injector.paste_text.assert_called_once()
                self.assertEqual("success", eventos[-1][0])
                self.assertEqual("Colado com Flash (limite no Smart)", eventos[-1][1])
                self.assertGreaterEqual(eventos[-1][2].get("duracao_ms", 0), 1800)

        # Resposta direta sem 429 mantém o sucesso padrão (sem menção de limite e sem duracao_ms extra).
        h_direto = _Pipeline()
        h_direto.setUp()
        self.addCleanup(h_direto.tearDown)
        eventos_dir = []
        h_direto.pipeline.ui_notifier = lambda st, msg=None, **kw: eventos_dir.append((st, msg, kw))
        svc_ok, _ = _servico([_resposta("Refinado direto no Smart.")], modelo=modelos_llm.SMART)
        h_direto.groq_service = svc_ok
        h_direto.pipeline.groq_service = svc_ok
        with patch.object(svc_ok, "transcribe", return_value="refino direto com varias palavras tecnicas"):
            h_direto.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="transcribe", app_context=("code.exe", "editor", "general"),
            ))
        self.assertEqual(("success", None, {}), eventos_dir[-1])

        # Recusa que vai para o Coder sem 429 mantém sucesso padrão (não diz limite).
        h_rec = _Pipeline()
        h_rec.setUp()
        self.addCleanup(h_rec.tearDown)
        eventos_rec = []
        h_rec.pipeline.ui_notifier = lambda st, msg=None, **kw: eventos_rec.append((st, msg, kw))
        svc_rec, _ = _servico([
            _resposta("Desculpe, mas não posso ajudar com isso."),
            _resposta("Desculpe, mas não posso ajudar com isso."),
            _resposta("Refinado pelo Coder."),
        ], modelo=modelos_llm.SMART)
        h_rec.groq_service = svc_rec
        h_rec.pipeline.groq_service = svc_rec
        with patch.object(svc_rec, "transcribe", return_value="Liste os modulos com falha de compilacao."):
            h_rec.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="transcribe", app_context=("code.exe", "editor", "general"),
            ))
        self.assertEqual(("success", None, {}), eventos_rec[-1])

        # Falha total (429 em todos) mantém o erro de falha do LLM (não vira sucesso com Flash).
        h_err = _Pipeline()
        h_err.setUp()
        self.addCleanup(h_err.tearDown)
        svc_err, _ = _servico([_http(groq.RateLimitError, 429)] * 2, modelo=modelos_llm.SMART)
        h_err.groq_service = svc_err
        h_err.pipeline.groq_service = svc_err
        with patch.object(svc_err, "transcribe", return_value="refino com limite em todos os modelos"):
            h_err.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="transcribe", app_context=("code.exe", "editor", "general"),
            ))
        self.assertEqual("error", h_err.ui[-1][0])
        self.assertNotIn("Colado com Flash", str(h_err.ui[-1][1]))

    def test_pipeline_aviso_429_em_apenas_copiar_enviar_e_transformacao_por_voz(self):
        """J01, J02, J03 e J20: aviso verde de fallback 429 em CLIPBOARD_ONLY, modo send e 'Willy, resuma...'."""
        # J01 / J03: Apenas copiar (CLIPBOARD_ONLY)
        h_copia = _Pipeline()
        h_copia.setUp()
        self.addCleanup(h_copia.tearDown)
        h_copia.pipeline.config_mgr.clipboard_only = True
        ev_copia = []
        h_copia.pipeline.ui_notifier = lambda st, msg=None, **kw: ev_copia.append((st, msg, kw))
        svc_c, _ = _servico([_http(groq.RateLimitError, 429), _resposta("Texto copiado no Flash.")], modelo=modelos_llm.SMART)
        h_copia.groq_service = svc_c
        h_copia.pipeline.groq_service = svc_c
        with patch.object(svc_c, "transcribe", return_value="texto tecnico para copiar apenas no clipboard"), \
                patch.object(ActionManager, "secure_copy", return_value=True) as copy_mock:
            res = h_copia.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="transcribe", app_context=("code.exe", "editor", "general"),
            ))
        self.assertTrue(res.success)
        copy_mock.assert_called_once()
        self.assertEqual("success", ev_copia[-1][0])
        self.assertEqual("Copiado com Flash (limite no Smart)", ev_copia[-1][1])
        self.assertGreaterEqual(ev_copia[-1][2].get("duracao_ms", 0), 1800)

        # J02: Ditar e enviar (modo send -> auto_send=True)
        h_env = _Pipeline()
        h_env.setUp()
        self.addCleanup(h_env.tearDown)
        ev_env = []
        h_env.pipeline.ui_notifier = lambda st, msg=None, **kw: ev_env.append((st, msg, kw))
        svc_e, _ = _servico([_http(groq.RateLimitError, 429), _resposta("Mensagem enviada pelo Flash.")], modelo=modelos_llm.SMART)
        h_env.groq_service = svc_e
        h_env.pipeline.groq_service = svc_e
        with patch.object(svc_e, "transcribe", return_value="mensagem tecnica para enviar agora mesmo"):
            res = h_env.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="send", app_context=("code.exe", "editor", "general"),
            ))
        self.assertTrue(res.success)
        h_env.injector.paste_text.assert_called_once()
        self.assertTrue(h_env.injector.paste_text.call_args.kwargs.get("auto_send"))
        self.assertEqual("success", ev_env[-1][0])
        self.assertEqual("Enviado com Flash (limite no Smart)", ev_env[-1][1])
        self.assertGreaterEqual(ev_env[-1][2].get("duracao_ms", 0), 1800)

        # J20: Transformação por comando de voz dentro do ditado ("Willy, resuma este texto")
        h_voz = _Pipeline()
        h_voz.setUp()
        self.addCleanup(h_voz.tearDown)
        ev_voz = []
        h_voz.pipeline.ui_notifier = lambda st, msg=None, **kw: ev_voz.append((st, msg, kw))
        svc_v, _ = _servico([_http(groq.RateLimitError, 429), _resposta("Resumo curto do relatorio.")], modelo=modelos_llm.SMART)
        h_voz.groq_service = svc_v
        h_voz.pipeline.groq_service = svc_v
        with patch.object(svc_v, "transcribe", return_value="Willy, resuma este documento tecnico"), \
                patch.object(ActionManager, "get_selected_text", return_value="Relatorio longo com metricas de rede."):
            res = h_voz.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="transcribe", app_context=("code.exe", "editor", "general"),
            ))
        self.assertTrue(res.success)
        h_voz.injector.paste_text.assert_called_once()
        self.assertEqual("success", ev_voz[-1][0])
        self.assertEqual("Colado com Flash (limite no Smart)", ev_voz[-1][1])
        self.assertGreaterEqual(ev_voz[-1][2].get("duracao_ms", 0), 1800)

    def test_recusa_aceita_entre_duas_familias_apos_429_registra_fallback(self):
        """J04: 429 no modelo escolhido seguido de recusa educada confirmada em duas famílias registra fallback_429."""
        recusa_educada = "Desculpe, mas não posso atender a esse pedido."
        servico, cliente = _servico(
            [
                _http(groq.RateLimitError, 429),
                _resposta(recusa_educada),
                _resposta(recusa_educada),
            ],
            modelo=modelos_llm.SMART,
        )
        out = servico.completar_com_reserva(
            cliente,
            [{"role": "user", "content": "Responda recusando educadamente o convite."}],
            0.0,
            64,
            2.0,
            entrada="Responda recusando educadamente o convite.",
            aceitar_recusa_entre_familias=True,
        )
        self.assertEqual(recusa_educada, out)
        self.assertEqual((modelos_llm.SMART, modelos_llm.CODER), servico.fallback_429_recente())

    def test_generate_agent_prompt_registra_fallback_429_e_pipeline_avisa_na_pilula(self):
        from core.pipeline import PipelineContext
        from core.pipeline.transcription_pipeline import DURACAO_AVISO_FALLBACK_429_MS
        from tests.test_fila_audio_falho import _Pipeline
        from tests.test_velocidade_medida import _wav

        missao = "/goal \"Auditar logs de rede\"\n\n1. FASE 1 (ANALISE): inspecionar timeouts e metricas."
        servico, _ = _servico([_http(groq.RateLimitError, 429), _resposta(missao)], modelo=modelos_llm.SMART)
        h = _Pipeline()
        h.setUp()
        self.addCleanup(h.tearDown)
        eventos = []
        h.pipeline.ui_notifier = lambda st, msg=None, **kw: eventos.append((st, msg, kw))
        h.groq_service = servico
        h.pipeline.groq_service = servico

        with patch.object(servico, "transcribe", return_value="crie uma missao para auditar logs de rede"), \
                patch("core.pipeline.transcription_pipeline.ContextManager.get_git_context", return_value=""):
            res = h.pipeline.process(PipelineContext(
                wav_bytes=_wav(2.0), modo="prompt", app_context=("code.exe", "editor", "general"),
            ))
        self.assertTrue(res.success)
        self.assertEqual((modelos_llm.SMART, modelos_llm.FLASH), servico.fallback_429_recente())
        self.assertEqual("success", eventos[-1][0])
        self.assertEqual("Colado com Flash (limite no Smart)", eventos[-1][1])
        self.assertEqual(DURACAO_AVISO_FALLBACK_429_MS, eventos[-1][2].get("duracao_ms"))

        # Controle 1: recusa sem 429 caindo no CODER nao registra fallback_429.
        svc_rec, _ = _servico(
            [_resposta("Desculpe, mas não posso ajudar com isso."), _resposta("I'm sorry, I can't assist."), _resposta(missao)],
            modelo=modelos_llm.SMART,
        )
        self.assertEqual(missao, svc_rec.generate_agent_prompt("auditar logs", estrito=True))
        self.assertIsNone(svc_rec.fallback_429_recente())

        # Controle 2: sucesso direto no modelo escolhido limpa fallback_429 anterior da mesma thread.
        svc_ok, _ = _servico([_resposta(missao)], modelo=modelos_llm.SMART)
        svc_ok._local.fallback_429 = (modelos_llm.SMART, modelos_llm.FLASH)
        self.assertEqual(missao, svc_ok.generate_agent_prompt("auditar logs", estrito=True))
        self.assertIsNone(svc_ok.fallback_429_recente())


def _erro_429(headers: dict[str, str] | None = None) -> groq.RateLimitError:
    pedido = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return groq.RateLimitError(
        "Rate limit reached",
        response=httpx.Response(429, headers=headers or {}, request=pedido),
        body=None,
    )


class TestEsperaAutomatica429ForaDasTraducoes(unittest.TestCase):
    TEXTO = "texto tecnico de monitoramento de filas e latencia no servidor"

    def test_refine_text_espera_curta_ate_10s_uma_vez_e_desiste_acima_ou_sem_cabecalho(self):
        # 1) retry-after <= 10 s (4 s e fronteira exata 10 s): dorme uma vez, avisa e recupera.
        for cabecalhos, espera_s, seg_msg in (
            ({"retry-after": "4"}, 4.0, 4),
            ({"x-ratelimit-reset-tokens": "10s"}, 10.0, 10),
        ):
            with self.subTest(cabecalhos=cabecalhos), patch("core.groq_service.time.sleep") as sleep_mock:
                avisos: list[str] = []
                erro = _erro_429(cabecalhos)
                svc, _ = _servico([erro, erro, _resposta("Texto tecnico revisado.")], modelo=modelos_llm.SMART)
                saida = svc.refine_text(self.TEXTO, estrito=True, progress_callback=avisos.append)
                self.assertEqual("Texto tecnico revisado.", saida)
                sleep_mock.assert_called_once_with(espera_s)
                self.assertEqual(
                    [f"Aguardando a cota da Groq ({seg_msg} s)...", "Willy refinando texto..."],
                    avisos,
                )
                # Recuperou no proprio Smart na 2a rodada: nao e fallback de modelo.
                self.assertIsNone(svc.fallback_429_recente())

        # 2) Acima de 10 s (10.1 s, 25 s) ou sem cabecalho (padrao 20 s > 10 s): desiste sem dormir.
        for cabecalhos in ({"retry-after": "10.1"}, {"retry-after": "25"}, {}):
            with self.subTest(desiste=cabecalhos), patch("core.groq_service.time.sleep") as sleep_mock:
                avisos = []
                erro = _erro_429(cabecalhos)
                svc, _ = _servico([erro, erro], modelo=modelos_llm.SMART)
                with self.assertRaises(FalhaDoLLM) as ctx:
                    svc.refine_text(self.TEXTO, estrito=True, progress_callback=avisos.append)
                self.assertIsInstance(ctx.exception.causa, groq.RateLimitError)
                sleep_mock.assert_not_called()
                self.assertEqual([], avisos)

        # 3) Dois 429 seguidos no ditado comum: dorme no maximo 1 vez e desiste no 2o 429.
        with patch("core.groq_service.time.sleep") as sleep_mock:
            erro = _erro_429({"retry-after": "3"})
            svc, _ = _servico([erro] * 6, modelo=modelos_llm.SMART)
            with self.assertRaises(FalhaDoLLM) as ctx:
                svc.refine_text(self.TEXTO, estrito=True)
            self.assertIsInstance(ctx.exception.causa, groq.RateLimitError)
            sleep_mock.assert_called_once_with(3.0)

        # 4) esperar_cota=False (ex.: teste guiado): nao dorme nem com retry-after curto.
        with patch("core.groq_service.time.sleep") as sleep_mock:
            erro = _erro_429({"retry-after": "2"})
            svc, _ = _servico([erro, erro, _resposta("Nao deve chegar.")], modelo=modelos_llm.SMART)
            with self.assertRaises(FalhaDoLLM):
                svc.refine_text(self.TEXTO, estrito=True, esperar_cota=False)
            sleep_mock.assert_not_called()

    def test_ata_transformar_e_acao_esperam_ate_65s_duas_vezes_e_desistem_no_terceiro_ou_acima_de_65s(self):
        etapas = [
            (
                "ata",
                lambda s, cb: s.summarize_meeting(self.TEXTO, estrito=True, progress_callback=cb),
                "## Ata Executiva\n- Monitorar latencia e filas do servidor.",
                "Willy gerando Ata Executiva...",
                FalhaDoLLM,
            ),
            (
                "transformar",
                lambda s, cb: s.transform_text("Relatorio tecnico detalhado.", "resuma", estrito=True, progress_callback=cb),
                "Resumo objetivo do relatorio.",
                "Willy transformando seleção com IA...",
                groq.RateLimitError,
            ),
            (
                "acao",
                lambda s, cb: ActionManager.process_action("explique o que e deadlock", s, progress_callback=cb),
                "Deadlock ocorre quando duas tarefas bloqueiam uma a outra.",
                "Willy executando ação...",
                groq.RateLimitError,
            ),
        ]
        for nome, chamar, ok_txt, retomada, erro_final in etapas:
            # 1 espera (35 s) recupera
            with self.subTest(etapa=nome, caso="uma_espera"), patch("core.groq_service.time.sleep") as sleep_mock:
                avisos: list[str] = []
                erro = _erro_429({"retry-after": "35"})
                svc, _ = _servico([erro, erro, _resposta(ok_txt)], modelo=modelos_llm.SMART)
                saida = chamar(svc, avisos.append)
                self.assertIn(ok_txt, saida)
                sleep_mock.assert_called_once_with(35.0)
                self.assertEqual(["Aguardando a cota da Groq (35 s)...", retomada], avisos)

            # 2 esperas seguidas (fronteira 65 s) ainda recuperam na 3a rodada
            with self.subTest(etapa=nome, caso="duas_esperas_65s"), patch("core.groq_service.time.sleep") as sleep_mock:
                erro = _erro_429({"x-ratelimit-reset-tokens": "1m5s"})
                svc, _ = _servico([erro, erro, erro, erro, _resposta(ok_txt)], modelo=modelos_llm.SMART)
                saida = chamar(svc, None)
                self.assertIn(ok_txt, saida)
                self.assertEqual([65.0, 65.0], [c.args[0] for c in sleep_mock.call_args_list])

            # 3o 429 seguido desiste apos dormir 2 vezes
            with self.subTest(etapa=nome, caso="tres_429_desiste"), patch("core.groq_service.time.sleep") as sleep_mock:
                erro = _erro_429({"retry-after": "15"})
                svc, _ = _servico([erro] * 6, modelo=modelos_llm.SMART)
                with self.assertRaises(erro_final) as ctx:
                    chamar(svc, None)
                if erro_final is FalhaDoLLM:
                    self.assertIsInstance(ctx.exception.causa, groq.RateLimitError)
                self.assertEqual([15.0, 15.0], [c.args[0] for c in sleep_mock.call_args_list])

            # Acima de 65 s (66 s) desiste sem dormir
            with self.subTest(etapa=nome, caso="acima_65s"), patch("core.groq_service.time.sleep") as sleep_mock:
                avisos = []
                erro = _erro_429({"retry-after": "66"})
                svc, _ = _servico([erro, erro], modelo=modelos_llm.SMART)
                with self.assertRaises(erro_final):
                    chamar(svc, avisos.append)
                sleep_mock.assert_not_called()
                self.assertEqual([], avisos)

            # 503 e erro de rede nunca dormem
            for nao_429 in (_http(groq.InternalServerError, 503), _sem_rede()):
                with self.subTest(etapa=nome, erro=type(nao_429).__name__), \
                        patch("core.groq_service.time.sleep") as sleep_mock:
                    svc, _ = _servico([nao_429, nao_429], modelo=modelos_llm.SMART)
                    with self.assertRaises(FalhaDoLLM if nome == "ata" else type(nao_429)):
                        chamar(svc, None)
                    sleep_mock.assert_not_called()

    def test_generate_agent_prompt_espera_cota_preservando_orcamento_25s_e_acao_repassa_progresso(self):
        missao = "/goal \"Auditar filas de retry\"\n\n1. FASE 1 (ANALISE): medir timeouts e latencias."
        erro_40 = _erro_429({"retry-after": "40"})
        relogio = [100.0]

        def _dormir_avancando_relogio(segundos: float) -> None:
            relogio[0] += segundos

        def _mono() -> float:
            relogio[0] += 0.2
            return relogio[0]

        avisos: list[str] = []
        svc, _ = _servico([erro_40, erro_40, _resposta(missao)], modelo=modelos_llm.SMART)
        with patch("core.groq_service.time.sleep", side_effect=_dormir_avancando_relogio) as sleep_mock, \
                patch("core.groq_service.time.monotonic", side_effect=_mono):
            saida = svc.generate_agent_prompt(
                "crie uma missao para auditar filas de retry",
                estrito=True,
                progress_callback=avisos.append,
            )
        self.assertEqual(missao, saida)
        sleep_mock.assert_called_once_with(40.0)
        self.assertEqual(
            [
                "Aguardando a cota da Groq (40 s)...",
                "Willy estruturando Missão de Agente (/goal)...",
            ],
            avisos,
        )

        # Rota de prompt no ActionManager.process_action repassa progress_callback e recupera.
        avisos_acao: list[str] = []
        erro_12 = _erro_429({"retry-after": "12"})
        svc2, _ = _servico([erro_12, erro_12, _resposta(missao)], modelo=modelos_llm.SMART)
        with patch("core.groq_service.time.sleep") as sleep_mock:
            saida_acao = ActionManager.process_action(
                "crie um prompt de agente para auditar filas",
                svc2,
                "contexto tecnico",
                progress_callback=avisos_acao.append,
            )
        self.assertEqual(missao, saida_acao)
        sleep_mock.assert_called_once_with(12.0)
        self.assertEqual(
            [
                "Aguardando a cota da Groq (12 s)...",
                "Willy estruturando Missão de Agente (/goal)...",
            ],
            avisos_acao,
        )

        # Acima de 65 s desiste sem dormir.
        with patch("core.groq_service.time.sleep") as sleep_mock:
            erro_70 = _erro_429({"retry-after": "70"})
            svc3, _ = _servico([erro_70, erro_70], modelo=modelos_llm.SMART)
            with self.assertRaises(groq.RateLimitError):
                svc3.generate_agent_prompt("crie uma missao tecnica", estrito=True)
            sleep_mock.assert_not_called()

    def test_multiplos_429_na_mesma_rodada_escolhem_a_menor_espera(self):
        # Smart pede 50 s, Flash pede 4 s -> escolhe 4 s, entao cabe ate no teto de 10 s do refine_text!
        erro_50 = _erro_429({"retry-after": "50"})
        erro_4 = _erro_429({"retry-after": "4"})
        svc, _ = _servico([erro_50, erro_4, erro_50, _resposta("Texto polido no Flash.")], modelo=modelos_llm.SMART)
        avisos: list[str] = []
        with patch("core.groq_service.time.sleep") as sleep_mock:
            saida = svc.refine_text(self.TEXTO, estrito=True, progress_callback=avisos.append)
        self.assertEqual("Texto polido no Flash.", saida)
        sleep_mock.assert_called_once_with(4.0)
        self.assertEqual(["Aguardando a cota da Groq (4 s)...", "Willy refinando texto..."], avisos)
        self.assertEqual((modelos_llm.SMART, modelos_llm.FLASH), svc.fallback_429_recente())

        # Ordem inversa: Smart pede 3 s, Flash pede 50 s -> mantem 3 s.
        erro_3 = _erro_429({"retry-after": "3"})
        svc2, _ = _servico([erro_3, erro_50, _resposta("Texto polido no Smart.")], modelo=modelos_llm.SMART)
        with patch("core.groq_service.time.sleep") as sleep_mock:
            saida2 = svc2.refine_text(self.TEXTO, estrito=True)
        self.assertEqual("Texto polido no Smart.", saida2)
        sleep_mock.assert_called_once_with(3.0)
        self.assertIsNone(svc2.fallback_429_recente())

        # Mesmo comportamento no generate_agent_prompt: Smart pede 70 s, Flash pede 6 s -> dorme 6 s e recupera.
        missao = "/goal \"Verificar alertas de disco\"\n\n1. FASE 1 (COLETA): revisar sensores."
        erro_70 = _erro_429({"retry-after": "70"})
        erro_6 = _erro_429({"retry-after": "6"})
        svc3, _ = _servico([erro_70, erro_6, erro_70, _resposta(missao)], modelo=modelos_llm.SMART)
        with patch("core.groq_service.time.sleep") as sleep_mock:
            saida3 = svc3.generate_agent_prompt("verificar alertas de disco", estrito=True)
        self.assertEqual(missao, saida3)
        sleep_mock.assert_called_once_with(6.0)
        self.assertEqual((modelos_llm.SMART, modelos_llm.FLASH), svc3.fallback_429_recente())

    def test_ping_e_validar_chave_nunca_dormem_em_429(self):
        erro_2 = _erro_429({"retry-after": "2"})
        svc, _ = _servico([erro_2, erro_2, _resposta("ok")], modelo=modelos_llm.SMART)
        with patch("core.groq_service.time.sleep") as sleep_mock:
            ok, _msg, _lat = svc.ping()
        self.assertFalse(ok)
        sleep_mock.assert_not_called()

        cli_val = MagicMock()
        cli_val.models.list.side_effect = erro_2
        with patch("core.groq_service.Groq", return_value=cli_val), \
                patch("core.groq_service.time.sleep") as sleep_mock:
            ok_v, _msg_v, _lat_v, info = svc.validar_chave("gsk_teste_chave")
        self.assertFalse(ok_v)
        self.assertEqual("429", info["codigo"])
        sleep_mock.assert_not_called()

    def test_pipeline_e_arquivo_externo_mostram_espera_de_cota_na_pilula(self):
        import os
        import tempfile

        cenarios = [
            (
                "transcribe",
                "monitoramento de filas e metricas do servidor principal",
                None,
                5,
                "Monitoramento de filas e métricas do servidor principal.",
                "Willy refinando texto...",
            ),
            (
                "meeting",
                "Alinhamos revisar as metas de desempenho do servidor na sexta.",
                None,
                25,
                "## Ata Executiva\n- Revisar metas de desempenho na sexta.",
                "Willy gerando Ata Executiva...",
            ),
            (
                "transform",
                "resuma em uma frase",
                "Documento extenso com procedimentos de implantacao.",
                18,
                "Procedimentos de implantação resumidos.",
                "Willy transformando seleção com IA...",
            ),
            (
                "transcribe",
                "Willy, resuma este relatorio tecnico",
                "Relatorio tecnico de rede com dez indicadores.",
                12,
                "Resumo dos dez indicadores de rede.",
                "Willy transformando seleção com IA...",
            ),
            (
                "transcribe",
                "Willy, explique o erro de socket recusado",
                "ConnectionRefusedError na porta 5432.",
                14,
                "Verifique se o serviço está escutando na porta 5432.",
                "Willy executando ação...",
            ),
            (
                "prompt",
                "crie uma missao para auditar backups diarios",
                None,
                30,
                "/goal \"Auditar backups diarios\"\n\n1. FASE 1 (CHECK): validar integridade dos arquivos.",
                "Willy estruturando Missão de Agente (/goal)...",
            ),
        ]
        for modo, fala, selecao, espera_s, resposta_ok, msg_retomada in cenarios:
            with self.subTest(modo=modo, fala=fala[:25]), patch("core.groq_service.time.sleep") as sleep_mock:
                h = _Pipeline()
                h.setUp()
                self.addCleanup(h.tearDown)
                erro = _erro_429({"retry-after": str(espera_s)})
                svc, _ = _servico([erro, erro, _resposta(resposta_ok)], modelo=modelos_llm.SMART)
                h.groq_service = svc
                h.pipeline.groq_service = svc
                with patch.object(svc, "transcribe", return_value=fala), \
                        patch.object(ActionManager, "get_selected_text", return_value=selecao or ""), \
                        patch("core.pipeline.transcription_pipeline.ContextManager.get_git_context", return_value=""):
                    res = h.pipeline.process(PipelineContext(
                        wav_bytes=_wav(2.0), modo=modo, selected_text=selecao,
                        app_context=("code.exe", "editor", "general"),
                    ))
                self.assertTrue(res.success)
                sleep_mock.assert_called_once_with(float(espera_s))
                msgs_proc = [msg for st, msg in h.ui if st == "processing" and msg]
                self.assertIn(f"Aguardando a cota da Groq ({espera_s} s)...", msgs_proc)
                idx_espera = msgs_proc.index(f"Aguardando a cota da Groq ({espera_s} s)...")
                self.assertEqual(msg_retomada, msgs_proc[idx_espera + 1])

        # Arquivo externo com gerar_ata=True tambem mostra espera e retomada na pilula.
        with patch("core.groq_service.time.sleep") as sleep_mock:
            h_arq = _Pipeline()
            h_arq.setUp()
            self.addCleanup(h_arq.tearDown)
            h_arq.pipeline.audio_mgr.is_recording = False
            erro_22 = _erro_429({"retry-after": "22"})
            ata_ok = "## Ata Executiva\n- Validar restauracao do banco."
            svc_arq, _ = _servico([erro_22, erro_22, _resposta(ata_ok)], modelo=modelos_llm.SMART)
            h_arq.groq_service = svc_arq
            h_arq.pipeline.groq_service = svc_arq
            tmp_dir = tempfile.mkdtemp()
            self.addCleanup(__import__("shutil").rmtree, tmp_dir, True)
            tmp_wav = os.path.join(tmp_dir, "reuniao.wav")
            with open(tmp_wav, "wb") as f:
                f.write(_wav(1.0))
            with patch.object(svc_arq, "transcribe_file", return_value="Transcrição completa da reunião técnica."), \
                    patch.object(ActionManager, "secure_copy", return_value=True):
                saida = h_arq.pipeline.transcrever_arquivo_externo(tmp_wav, gerar_ata=True)
            self.assertIsNotNone(saida)
            self.assertIn("Validar restauracao do banco", saida)
            sleep_mock.assert_called_once_with(22.0)
            msgs_arq = [msg for st, msg in h_arq.ui if st == "processing" and msg]
            self.assertEqual(
                [
                    "Transcrevendo arquivo...",
                    "Willy gerando Ata Executiva...",
                    "Aguardando a cota da Groq (22 s)...",
                    "Willy gerando Ata Executiva...",
                ],
                msgs_arq,
            )


if __name__ == "__main__":
    unittest.main()
