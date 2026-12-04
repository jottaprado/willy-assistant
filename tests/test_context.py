"""
Testes unitários para o módulo core.context.ContextManager.
"""

import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

import core.context as context_mod
from core.context import APP_CATEGORY_MAP, ContextCategory, ContextManager


class TestContextManager(unittest.TestCase):

    def test_app_category_mappings(self):
        self.assertEqual(APP_CATEGORY_MAP.get("code.exe"), ContextCategory.CODING)
        self.assertEqual(APP_CATEGORY_MAP.get("cursor.exe"), ContextCategory.CODING)
        self.assertEqual(APP_CATEGORY_MAP.get("whatsapp.exe"), ContextCategory.MESSAGING)
        self.assertEqual(APP_CATEGORY_MAP.get("slack.exe"), ContextCategory.MESSAGING)
        self.assertEqual(APP_CATEGORY_MAP.get("winword.exe"), ContextCategory.DOCUMENT)
        self.assertEqual(APP_CATEGORY_MAP.get("chrome.exe"), ContextCategory.BROWSER)

    def test_get_foreground_app_classifies_process_and_handles_zero_hwnd(self):
        """AUD-105: Verifica deterministicamente get_foreground_app com mocks Win32 e psutil."""
        fake_u32 = MagicMock()
        fake_u32.GetForegroundWindow.return_value = 0
        with patch.object(context_mod, "user32", fake_u32):
            self.assertEqual(
                ContextManager.get_foreground_app(),
                ("desktop.exe", "Área de Trabalho", ContextCategory.GENERAL),
            )

        fake_u32.GetForegroundWindow.return_value = 4242
        fake_u32.GetWindowTextLengthW.return_value = 18

        def _preencher_titulo(_hwnd, buf, _max_len):
             buf.value = "willy.py - VS Code"
             return len(buf.value)

        fake_u32.GetWindowTextW.side_effect = _preencher_titulo
        fake_k32 = MagicMock()
        fake_k32.OpenProcess.return_value = 999

        def _preencher_exe(_hproc, _flags, buf, size_ptr):
            buf.value = r"C:\Program Files\Microsoft VS Code\Code.exe"
            return True

        fake_k32.QueryFullProcessImageNameW.side_effect = _preencher_exe

        with patch.object(context_mod, "user32", fake_u32), \
             patch.object(context_mod, "kernel32", fake_k32):
            exe, title, category = ContextManager.get_foreground_app()

        fake_k32.CloseHandle.assert_called_once_with(999)

        self.assertEqual(exe, "code.exe")
        self.assertEqual(title, "willy.py - VS Code")
        self.assertEqual(category, ContextCategory.CODING)

    def test_prompt_instructions(self):
        inst_code = ContextManager.get_context_prompt_instruction(ContextCategory.CODING)
        self.assertIn("desenvolvimento", inst_code.lower())

        inst_msg = ContextManager.get_context_prompt_instruction(ContextCategory.MESSAGING)
        self.assertIn("mensagens", inst_msg.lower())

        inst_doc = ContextManager.get_context_prompt_instruction(ContextCategory.DOCUMENT)
        self.assertIn("documentos", inst_doc.lower())

        inst_gen = ContextManager.get_context_prompt_instruction(ContextCategory.GENERAL)
        self.assertEqual(inst_gen, "")

    def test_get_git_context_handles_non_git_cleanly(self):
        # AUD-027: Quando o título da janela não contém caminho de diretório, não deve fazer
        # fallback para os.getcwd() (que vazava o próprio repositório do Willy).
        with patch("subprocess.run") as mock_run:
            ctx = ContextManager.get_git_context("Bloco de Notas", "notepad.exe")
            self.assertEqual(ctx, "")
            mock_run.assert_not_called()

    def test_get_git_context_with_mocked_git(self):
        chamadas_kwargs = []

        def mock_subprocess(cmd, **kwargs):
            chamadas_kwargs.append(kwargs)
            mock = MagicMock()
            mock.returncode = 0
            if "rev-parse" in cmd and "--is-inside-work-tree" in cmd:
                mock.stdout = "true\n"
            elif "branch" in cmd:
                mock.stdout = "feature/agent-prompt\n"
            elif "status" in cmd:
                mock.stdout = " M willy.py\n"
            elif "log" in cmd:
                mock.stdout = "abc1234 feat: improve agent prompts\n"
            else:
                mock.stdout = "my-repo\n"
            return mock

        with patch("subprocess.run", side_effect=mock_subprocess):
            titulo = f"willy.py - {os.getcwd()} - Visual Studio Code"
            ctx = ContextManager.get_git_context(titulo, "code.exe")
            self.assertIsInstance(ctx, str)
            self.assertIn("CONTEXTO GIT", ctx)
            self.assertIn("feature/agent-prompt", ctx)
            self.assertIn("willy.py", ctx)
            if sys.platform == "win32":
                for kw in chamadas_kwargs:
                    self.assertEqual(
                        kw.get("creationflags"),
                        subprocess.CREATE_NO_WINDOW,
                        "AUD-027: subprocess.run do git deve usar CREATE_NO_WINDOW no Windows",
                    )


class TestGitContextVSCode(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile

        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # Em disco recém-criado sob carga/CI no Windows, git.exe pode oscilar acima de 0,4 s.
        # Mantemos o timeout de produção em 0,4 s (validado em test_timeout_padrao_git_e_0_4s).
        self._p_timeout = patch.object(context_mod, "GIT_TIMEOUT_S", 5.0)
        self._p_timeout.start()
        self.addCleanup(self._p_timeout.stop)

    def _criar_repo(self, rel_path: str, branch: str = "feat/demo", mensagem: str = "init demo") -> str:
        caminho = os.path.join(self.tmp, rel_path)
        os.makedirs(caminho, exist_ok=True)
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Dev Teste",
            "GIT_AUTHOR_EMAIL": "dev@example.com",
            "GIT_COMMITTER_NAME": "Dev Teste",
            "GIT_COMMITTER_EMAIL": "dev@example.com",
        }
        for cmd in (
            ["git", "-C", caminho, "init", "-b", branch],
            ["git", "-C", caminho, "config", "commit.gpgsign", "false"],
        ):
            subprocess.run(cmd, check=True, capture_output=True, creationflags=flags, env=env)
        with open(os.path.join(caminho, "README.md"), "w", encoding="utf-8") as f:
            f.write("# demo\n")
        subprocess.run(["git", "-C", caminho, "add", "README.md"], check=True, capture_output=True, creationflags=flags, env=env)
        subprocess.run(["git", "-C", caminho, "commit", "-m", mensagem], check=True, capture_output=True, creationflags=flags, env=env)
        return caminho

    @staticmethod
    def _uri(caminho: str) -> str:
        from pathlib import Path

        return Path(caminho).resolve().as_uri()

    def _gravar_storage(self, dados: dict) -> str:
        import json

        arq = os.path.join(self.tmp, "storage.json")
        with open(arq, "w", encoding="utf-8") as f:
            json.dump(dados, f)
        return arq

    def test_resolve_repositorio_vscode_pelo_nome_da_pasta_no_storage(self):
        repo = self._criar_repo("servico-pagamentos", branch="fix/fila", mensagem="ajusta fila local")
        storage = self._gravar_storage({
            "windowsState": {"openedWindows": [{"folder": self._uri(repo)}]},
        })
        ctx = ContextManager.get_git_context(
            "worker.py - servico-pagamentos - Visual Studio Code",
            "code.exe",
            storage_paths=[storage],
        )
        self.assertIn("[CONTEXTO GIT ATIVO]:", ctx)
        self.assertIn("- Repositório: servico-pagamentos", ctx)
        self.assertIn("- Branch Atual: fix/fila", ctx)
        self.assertIn("ajusta fila local", ctx)

    def test_resolve_repositorio_cursor_pelo_historico_recente(self):
        repo = self._criar_repo("motor-busca", branch="main", mensagem="commit inicial motor")
        storage = self._gravar_storage({
            "openedPathsList": {"entries": [{"folderUri": self._uri(repo)}]},
        })
        ctx = ContextManager.get_git_context(
            "index.py - motor-busca - Cursor",
            "cursor.exe",
            storage_paths=[storage],
        )
        self.assertIn("- Repositório: motor-busca", ctx)
        self.assertIn("commit inicial motor", ctx)

    def test_janela_aberta_desempata_sobre_historico_recente(self):
        repo_aberto = self._criar_repo(os.path.join("ativos", "portal-web"), branch="feat/aberta", mensagem="repo aberto")
        repo_antigo = self._criar_repo(os.path.join("arquivo", "portal-web"), branch="feat/antigo", mensagem="repo antigo")
        storage = self._gravar_storage({
            "windowsState": {"openedWindows": [{"folder": self._uri(repo_aberto)}]},
            "openedPathsList": {
                "entries": [
                    {"folderUri": self._uri(repo_aberto)},
                    {"folderUri": self._uri(repo_antigo)},
                ]
            },
        })
        ctx = ContextManager.get_git_context(
            "app.ts - portal-web - Visual Studio Code",
            "code.exe",
            storage_paths=[storage],
        )
        self.assertIn("- Branch Atual: feat/aberta", ctx)
        self.assertIn("repo aberto", ctx)

    def test_ambiguidade_sem_desempate_retorna_vazio(self):
        repo_a = self._criar_repo(os.path.join("a", "api-core"), branch="feat/a", mensagem="repo a")
        repo_b = self._criar_repo(os.path.join("b", "api-core"), branch="feat/b", mensagem="repo b")
        storage = self._gravar_storage({
            "openedPathsList": {
                "entries": [
                    {"folderUri": self._uri(repo_a)},
                    {"folderUri": self._uri(repo_b)},
                ]
            },
        })
        ctx = ContextManager.get_git_context(
            "routes.py - api-core - Visual Studio Code",
            "code.exe",
            storage_paths=[storage],
        )
        self.assertEqual("", ctx)

    def test_ignora_uri_remoto_e_caminho_unc_sem_tocar_rede(self):
        # Mesmo quando o path do URI coincide com um repo local real, scheme remoto ou netloc
        # (servidor) nao podem ser aceitos como caminho local.
        repo_local = self._criar_repo("meu-repo", branch="main", mensagem="repo local armadilha")
        path_posix = "/" + repo_local.replace("\\", "/")
        storage = self._gravar_storage({
            "windowsState": {
                "openedWindows": [
                    {"folder": f"vscode-remote://ssh-remote+prod{path_posix}"},
                    {"folder": f"file://servidor-interno{path_posix}"},
                    {"folder": "file:///%5C%5Cservidor-interno%5Cshare%5Cmeu-repo"},
                ]
            },
            "openedPathsList": {
                "entries": [
                    {"folderUri": f"vscode-remote://wsl+ubuntu{path_posix}"},
                    {"folderUri": f"file://outro-host{path_posix}"},
                ]
            },
        })
        isdir_real = os.path.isdir
        verificados = []

        def _isdir_espiao(p):
            verificados.append(str(p))
            return isdir_real(p)

        with patch("os.path.isdir", side_effect=_isdir_espiao), patch("subprocess.run") as run_mock:
            ctx1 = ContextManager.get_git_context(
                "main.py - meu-repo - Visual Studio Code",
                "code.exe",
                storage_paths=[storage],
            )
            ctx2 = ContextManager.get_git_context(
                r"\\servidor-interno\share\meu-repo - Visual Studio Code",
                "code.exe",
                storage_paths=[storage],
            )
        self.assertEqual("", ctx1)
        self.assertEqual("", ctx2)
        run_mock.assert_not_called()
        for p in verificados:
            self.assertFalse(p.startswith(("\\\\", "//")), f"UNC nao deve chegar a os.path.isdir: {p!r}")

    def test_caminho_absoluto_no_titulo_vence_busca_secundaria(self):
        repo_titulo = self._criar_repo(os.path.join("dir_titulo", "meu-repo"), branch="feat/titulo", mensagem="commit titulo")
        repo_storage = self._criar_repo(os.path.join("dir_storage", "meu-repo"), branch="feat/storage", mensagem="commit storage")
        storage = self._gravar_storage({
            "windowsState": {"openedWindows": [{"folder": self._uri(repo_storage)}]},
        })
        ctx = ContextManager.get_git_context(
            f"main.py - {repo_titulo} - Visual Studio Code",
            "code.exe",
            storage_paths=[storage],
        )
        self.assertIn("- Branch Atual: feat/titulo", ctx)
        self.assertIn("commit titulo", ctx)

    def test_workspace_roots_injetado_resolve_por_nome(self):
        raiz = os.path.join(self.tmp, "workspaces")
        self._criar_repo(os.path.join("workspaces", "leitor-csv"), branch="feat/raiz", mensagem="commit raiz")
        ctx = ContextManager.get_git_context(
            "parser.py - leitor-csv - Visual Studio Code",
            "code.exe",
            storage_paths=[],
            workspace_roots=[raiz],
        )
        self.assertIn("- Repositório: leitor-csv", ctx)
        self.assertIn("- Branch Atual: feat/raiz", ctx)

    def test_timeout_padrao_git_e_0_4s(self):
        self._p_timeout.stop()
        self.assertEqual(0.4, context_mod.GIT_TIMEOUT_S)
        timeouts = []

        def _run_falso(cmd, **kw):
            timeouts.append(kw.get("timeout"))
            m = MagicMock()
            m.returncode = 0
            m.stdout = "true\n" if "--is-inside-work-tree" in cmd else "main\n"
            return m

        with patch("subprocess.run", side_effect=_run_falso):
            ContextManager.get_git_context(f"a.py - {self.tmp} - Visual Studio Code", "code.exe", storage_paths=[])
        self.assertTrue(timeouts)
        self.assertTrue(all(t == 0.4 for t in timeouts), timeouts)


if __name__ == "__main__":
    unittest.main()
