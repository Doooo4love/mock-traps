import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mock_traps import main, scan_file, scan_text  # noqa: E402


def codes(source, filename="<stdin>"):
    return [f.code for f in scan_text(source, filename=filename)]


def run_cli(argv, stdin_text=None):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        if stdin_text is None:
            rc = main(argv)
        else:
            with mock.patch.object(sys, "stdin",
                                   io.StringIO(stdin_text)):
                rc = main(argv)
    return rc, out.getvalue(), err.getvalue()


class SyntaxErrorRule(unittest.TestCase):
    def test_unparseable(self):
        self.assertIn("MT001", codes("def broken(:\n"))

    def test_parseable_clean(self):
        self.assertEqual([], codes("x = 1\n"))

    def test_syntax_error_is_error_with_col(self):
        findings = scan_text("def broken(:\n")
        self.assertEqual("error", findings[0].severity)
        self.assertGreaterEqual(findings[0].col, 1)


class PatchWhereUsed(unittest.TestCase):
    def test_from_import_bound(self):
        src = ("from app.mailer import send_email\n"
               "def test_it():\n"
               "    with patch('app.mailer.send_email'):\n"
               "        send_email('a@b.c')\n")
        self.assertIn("MT002", codes(src))

    def test_patch_where_used_ok(self):
        src = ("from app.mailer import send_email\n"
               "def test_it():\n"
               "    with patch('app.service.send_email'):\n"
               "        run()\n")
        self.assertNotIn("MT002", codes(src))

    def test_module_import_ok(self):
        src = ("from app import service\n"
               "def test_it():\n"
               "    with patch('app.mailer.send_email'):\n"
               "        service.run()\n")
        self.assertNotIn("MT002", codes(src))

    def test_not_used_bare_ok(self):
        src = ("from app.mailer import send_email\n"
               "def test_it():\n"
               "    with patch('app.mailer.send_email'):\n"
               "        run()\n")
        self.assertNotIn("MT002", codes(src))


class MockWithoutSpec(unittest.TestCase):
    def test_plain_mock(self):
        self.assertIn("MT003", codes("m = Mock()\n"))

    def test_magic_mock(self):
        self.assertIn("MT003", codes("m = MagicMock()\n"))

    def test_patch_no_autospec(self):
        src = "with patch('app.service.send'):\n    pass\n"
        self.assertIn("MT003", codes(src))

    def test_spec_ok(self):
        self.assertNotIn("MT003", codes("m = Mock(spec=Client)\n"))

    def test_spec_set_ok(self):
        self.assertNotIn("MT003",
                         codes("m = Mock(spec_set=Client)\n"))

    def test_autospec_ok(self):
        src = "with patch('app.service.send', autospec=True):\n    pass\n"
        self.assertNotIn("MT003", codes(src))

    def test_is_info(self):
        findings = scan_text("m = Mock()\n")
        self.assertEqual("info", findings[0].severity)

    def test_aliased_import(self):
        src = ("from unittest.mock import MagicMock as MM\n"
               "m = MM()\n")
        self.assertIn("MT003", codes(src))

    def test_module_attribute_form(self):
        src = "from unittest import mock\nm = mock.Mock()\n"
        self.assertIn("MT003", codes(src))


class AssertTypo(unittest.TestCase):
    def test_was_called(self):
        self.assertIn("MT004", codes("mock_send.was_called()\n"))

    def test_assert_spelling(self):
        src = "mock_send.assert_called_once_withh(1)\n"
        self.assertIn("MT004", codes(src))

    def test_assert_call_count(self):
        self.assertIn("MT004",
                      codes("mock_send.assert_call_count(1)\n"))

    def test_real_assert_ok(self):
        self.assertNotIn("MT004",
                         codes("mock_send.assert_called_once()\n"))

    def test_real_assert_with_ok(self):
        src = "mock_send.assert_called_once_with(1)\n"
        self.assertNotIn("MT004", codes(src))

    def test_non_mock_receiver_ok(self):
        src = "client.assert_something()\n"
        self.assertNotIn("MT004", codes(src))

    def test_unittest_assert_ok(self):
        self.assertNotIn("MT004",
                         codes("self.assertEqual(a, b)\n"))


class AssertNotCalled(unittest.TestCase):
    def test_bare_statement(self):
        self.assertIn("MT005", codes("mock_send.assert_called\n"))

    def test_in_assert(self):
        self.assertIn("MT005",
                      codes("assert mock_send.assert_called_once\n"))

    def test_called_ok(self):
        self.assertNotIn("MT005",
                         codes("mock_send.assert_called()\n"))

    def test_plain_attribute_ok(self):
        self.assertNotIn("MT005", codes("x = mock_send.result\n"))


class TruthinessAssert(unittest.TestCase):
    def test_assert_attribute(self):
        self.assertIn("MT006", codes("assert mock_send.sent_ok\n"))

    def test_assert_call_result(self):
        self.assertIn("MT006", codes("assert mock_send()\n"))

    def test_assert_true_attribute(self):
        src = "self.assertTrue(mock_send.sent_ok)\n"
        self.assertIn("MT006", codes(src))

    def test_assert_mock_result_var(self):
        src = "result = mock_send()\nassert result\n"
        self.assertIn("MT006", codes(src))

    def test_assert_called_attr_ok(self):
        self.assertNotIn("MT006", codes("assert mock_send.called\n"))

    def test_assert_call_count_compare_ok(self):
        src = "assert mock_send.call_count == 1\n"
        self.assertNotIn("MT006", codes(src))

    def test_assert_real_value_ok(self):
        self.assertNotIn("MT006", codes("assert result == 42\n"))


class PatcherLifecycle(unittest.TestCase):
    def test_never_started(self):
        src = "patcher = patch('app.service.send')\nrun()\n"
        self.assertIn("MT007", codes(src))

    def test_started_ok(self):
        src = ("patcher = patch('app.service.send')\n"
               "patcher.start()\npatcher.stop()\n")
        self.assertNotIn("MT007", codes(src))

    def test_context_manager_ok(self):
        src = "with patch('app.service.send') as m:\n    run()\n"
        self.assertNotIn("MT007", codes(src))

    def test_returned_patcher_ok(self):
        src = ("def make():\n"
               "    patcher = patch('app.service.send')\n"
               "    return patcher\n")
        self.assertNotIn("MT007", codes(src))

    def test_started_never_stopped(self):
        src = ("patcher = patch('app.service.send')\n"
               "patcher.start()\nrun()\n")
        self.assertIn("MT008", codes(src))

    def test_stopped_ok(self):
        src = ("patcher = patch('app.service.send')\n"
               "patcher.start()\nrun()\npatcher.stop()\n")
        self.assertNotIn("MT008", codes(src))

    def test_add_cleanup_ok(self):
        src = ("def setUp(self):\n"
               "    patcher = patch('app.service.send')\n"
               "    patcher.start()\n"
               "    self.addCleanup(patcher.stop)\n")
        self.assertNotIn("MT008", codes(src))

    def test_stopall_ok(self):
        src = ("patcher = patch('app.service.send')\n"
               "patcher.start()\nrun()\npatch.stopall()\n")
        self.assertNotIn("MT008", codes(src))

    def test_anonymous_start(self):
        src = "patch('app.service.send').start()\nrun()\n"
        self.assertIn("MT008", codes(src))


class PatchDecorators(unittest.TestCase):
    def test_too_many_mocks(self):
        src = ("@patch('app.service.send')\n"
               "@patch('app.service.save')\n"
               "def test_it(mock_send):\n    pass\n")
        self.assertIn("MT009", codes(src))

    def test_enough_params_ok(self):
        src = ("@patch('app.service.send')\n"
               "def test_it(mock_send):\n    pass\n")
        self.assertNotIn("MT009", codes(src))

    def test_new_suppresses_injection(self):
        src = ("@patch('app.service.send', new=Mock())\n"
               "def test_it():\n    pass\n")
        self.assertNotIn("MT009", codes(src))

    def test_order_mismatch(self):
        src = ("@patch('app.service.send_email')\n"
               "@patch('app.service.charge_card')\n"
               "def test_it(self, mock_send_email,\n"
               "            mock_charge_card):\n    pass\n")
        self.assertIn("MT010", codes(src))

    def test_order_correct_ok(self):
        src = ("@patch('app.service.send_email')\n"
               "@patch('app.service.charge_card')\n"
               "def test_it(self, mock_charge_card,\n"
               "            mock_send_email):\n    pass\n")
        self.assertNotIn("MT010", codes(src))

    def test_single_decorator_ok(self):
        src = ("@patch('app.service.send')\n"
               "def test_it(mock_send):\n    pass\n")
        self.assertNotIn("MT010", codes(src))


class PatchOptions(unittest.TestCase):
    def test_create_true(self):
        src = "with patch('app.service.send', create=True):\n    pass\n"
        self.assertIn("MT011", codes(src))

    def test_create_false_ok(self):
        src = "with patch('app.service.send', create=False):\n    pass\n"
        self.assertNotIn("MT011", codes(src))

    def test_patch_builtins(self):
        src = "with patch('builtins.open'):\n    pass\n"
        self.assertIn("MT012", codes(src))

    def test_patch_where_used_builtin_ok(self):
        src = "with patch('app.service.open'):\n    pass\n"
        self.assertNotIn("MT012", codes(src))

    def test_private_internal(self):
        src = "with patch('app.service._send'):\n    pass\n"
        self.assertIn("MT036", codes(src))

    def test_public_ok(self):
        src = "with patch('app.service.send'):\n    pass\n"
        self.assertNotIn("MT036", codes(src))

    def test_conflicting_new_new_callable(self):
        src = ("with patch('app.service.send', new=Mock(),\n"
               "           new_callable=Mock):\n    pass\n")
        self.assertIn("MT033", codes(src))

    def test_conflicting_spec_autospec(self):
        src = ("with patch('app.service.send', spec=['x'],\n"
               "           autospec=True):\n    pass\n")
        self.assertIn("MT033", codes(src))

    def test_autospec_alone_ok(self):
        src = "with patch('app.service.send', autospec=True):\n    pass\n"
        self.assertNotIn("MT033", codes(src))


class PatchTargetMalformed(unittest.TestCase):
    def test_no_dot(self):
        self.assertIn("MT032", codes("patch('open')\n"))

    def test_object_not_string(self):
        src = "patch(app.service.send)\n"
        self.assertIn("MT032", codes(src))

    def test_no_args(self):
        self.assertIn("MT032", codes("patch()\n"))

    def test_patch_object_string(self):
        self.assertIn("MT032", codes("patch.object('os', 'getcwd')\n"))

    def test_patch_object_missing_attr(self):
        self.assertIn("MT032", codes("patch.object(client)\n"))

    def test_dotted_string_ok(self):
        src = "with patch('app.service.send'):\n    pass\n"
        self.assertNotIn("MT032", codes(src))

    def test_variable_target_ok(self):
        src = "with patch(target):\n    pass\n"
        self.assertNotIn("MT032", codes(src))

    def test_patch_object_ok(self):
        src = "with patch.object(client, 'send'):\n    pass\n"
        self.assertNotIn("MT032", codes(src))


class Tautology(unittest.TestCase):
    def test_compare_to_return_value(self):
        src = "assert mock_send() == mock_send.return_value\n"
        self.assertIn("MT013", codes(src))

    def test_assert_equal_tautology(self):
        src = ("self.assertEqual(mock_send(),\n"
               "                 mock_send.return_value)\n")
        self.assertIn("MT013", codes(src))

    def test_compare_to_expected_ok(self):
        src = "assert mock_send() == 'sent'\n"
        self.assertNotIn("MT013", codes(src))

    def test_compare_self(self):
        src = "assert mock_send.call_count == mock_send.call_count\n"
        self.assertIn("MT013", codes(src))


class ReturnValueAndSideEffect(unittest.TestCase):
    def test_exception_in_return_value(self):
        src = "mock_send.return_value = ValueError('no')\n"
        self.assertIn("MT014", codes(src))

    def test_exception_class_in_return_value(self):
        src = "m = Mock(return_value=ValueError)\n"
        self.assertIn("MT014", codes(src))

    def test_exception_in_side_effect_ok(self):
        src = "mock_send.side_effect = ValueError('no')\n"
        self.assertNotIn("MT014", codes(src))

    def test_plain_return_value_ok(self):
        src = "mock_send.return_value = 42\n"
        self.assertNotIn("MT014", codes(src))

    def test_side_effect_number(self):
        self.assertIn("MT015", codes("mock_send.side_effect = 42\n"))

    def test_side_effect_bool_kwarg(self):
        self.assertIn("MT015", codes("m = Mock(side_effect=True)\n"))

    def test_side_effect_list_ok(self):
        src = "mock_send.side_effect = [1, 2]\n"
        self.assertNotIn("MT015", codes(src))
        self.assertNotIn("MT016", codes(src))

    def test_side_effect_string(self):
        src = "mock_send.side_effect = 'ok'\n"
        self.assertIn("MT016", codes(src))

    def test_side_effect_dict(self):
        src = "mock_send.side_effect = {'a': 1}\n"
        self.assertIn("MT016", codes(src))

    def test_side_effect_function_ok(self):
        src = "mock_send.side_effect = lambda x: x\n"
        self.assertNotIn("MT016", codes(src))

    def test_both_configured_kwargs(self):
        src = "m = Mock(return_value=1, side_effect=[2])\n"
        self.assertIn("MT017", codes(src))

    def test_both_configured_assignments(self):
        src = ("def test_it():\n"
               "    mock_send.return_value = 1\n"
               "    mock_send.side_effect = [2]\n")
        self.assertIn("MT017", codes(src))

    def test_only_one_ok(self):
        src = ("def test_it():\n"
               "    mock_send.return_value = 1\n"
               "    run()\n")
        self.assertNotIn("MT017", codes(src))

    def test_side_effect_cleared_ok(self):
        src = ("def test_it():\n"
               "    mock_send.return_value = 1\n"
               "    mock_send.side_effect = None\n")
        self.assertNotIn("MT017", codes(src))


class AsyncMocks(unittest.TestCase):
    def test_await_plain_mock(self):
        src = ("async def test_it():\n"
               "    mock_fetch = Mock()\n"
               "    await mock_fetch(7)\n")
        self.assertIn("MT018", codes(src))

    def test_await_magic_mock(self):
        src = ("async def test_it():\n"
               "    mock_fetch = MagicMock()\n"
               "    await mock_fetch(7)\n")
        self.assertIn("MT018", codes(src))

    def test_await_async_mock_ok(self):
        src = ("async def test_it():\n"
               "    mock_fetch = AsyncMock()\n"
               "    await mock_fetch(7)\n")
        self.assertNotIn("MT018", codes(src))

    def test_await_unknown_ok(self):
        src = ("async def test_it():\n"
               "    await fetch(7)\n")
        self.assertNotIn("MT018", codes(src))

    def test_assert_awaited_on_plain(self):
        src = ("mock_fetch = Mock()\n"
               "mock_fetch.assert_awaited_once()\n")
        self.assertIn("MT019", codes(src))

    def test_assert_awaited_on_async_ok(self):
        src = ("mock_fetch = AsyncMock()\n"
               "mock_fetch.assert_awaited_once()\n")
        self.assertNotIn("MT019", codes(src))

    def test_assert_called_on_async(self):
        src = ("mock_fetch = AsyncMock()\n"
               "mock_fetch.assert_called_once()\n")
        self.assertIn("MT020", codes(src))

    def test_assert_called_on_plain_ok(self):
        src = ("mock_fetch = Mock()\n"
               "mock_fetch.assert_called_once()\n")
        self.assertNotIn("MT020", codes(src))

    def test_patch_new_callable_async(self):
        src = ("def test_it():\n"
               "    with patch('app.service.fetch',\n"
               "               new_callable=AsyncMock) as m:\n"
               "        m.assert_called()\n")
        self.assertIn("MT020", codes(src))


class MockOpen(unittest.TestCase):
    def test_wrong_level(self):
        src = ("m = mock_open(read_data='x')\n"
               "m.read.return_value = 'y'\n")
        self.assertIn("MT021", codes(src))

    def test_right_level_ok(self):
        src = ("m = mock_open(read_data='x')\n"
               "m.return_value.read.return_value = 'y'\n")
        self.assertNotIn("MT021", codes(src))

    def test_read_data_number(self):
        self.assertIn("MT022", codes("m = mock_open(read_data=42)\n"))

    def test_read_data_string_ok(self):
        self.assertNotIn("MT022",
                         codes("m = mock_open(read_data='x')\n"))

    def test_read_twice(self):
        src = ("def test_it():\n"
               "    with patch('app.service.open',\n"
               "               mock_open(read_data='x')):\n"
               "        handle = open('f')\n"
               "        a = handle.read()\n"
               "        b = handle.read()\n")
        self.assertIn("MT023", codes(src))

    def test_read_seek_read_ok(self):
        src = ("def test_it():\n"
               "    with patch('app.service.open',\n"
               "               mock_open(read_data='x')):\n"
               "        handle = open('f')\n"
               "        a = handle.read()\n"
               "        handle.seek(0)\n"
               "        b = handle.read()\n")
        self.assertNotIn("MT023", codes(src))

    def test_read_once_ok(self):
        src = ("def test_it():\n"
               "    with patch('app.service.open',\n"
               "               mock_open(read_data='x')):\n"
               "        handle = open('f')\n"
               "        a = handle.read()\n")
        self.assertNotIn("MT023", codes(src))


class Environ(unittest.TestCase):
    def test_patch_dict_environ_no_clear(self):
        src = "with patch.dict(os.environ, {'A': '1'}):\n    pass\n"
        self.assertIn("MT024", codes(src))

    def test_patch_dict_clear_ok(self):
        src = ("with patch.dict(os.environ, {'A': '1'},\n"
               "                clear=True):\n    pass\n")
        self.assertNotIn("MT024", codes(src))

    def test_patch_dict_other_ok(self):
        src = "with patch.dict(config, {'A': '1'}):\n    pass\n"
        self.assertNotIn("MT024", codes(src))

    def test_environ_assignment(self):
        src = "def test_it():\n    os.environ['A'] = '1'\n"
        self.assertIn("MT025", codes(src))

    def test_environ_update(self):
        src = "def test_it():\n    os.environ.update(A='1')\n"
        self.assertIn("MT025", codes(src))

    def test_monkeypatch_ok(self):
        src = "def test_it(monkeypatch):\n    monkeypatch.setenv('A', '1')\n"
        self.assertNotIn("MT025", codes(src))

    def test_patch_dict_context_ok(self):
        src = ("def test_it():\n"
               "    with patch.dict(os.environ, {'A': '1'}):\n"
               "        os.environ['B'] = '2'\n")
        self.assertNotIn("MT025", codes(src))


class DatetimePatch(unittest.TestCase):
    def test_patch_datetime_class(self):
        src = "with patch('datetime.datetime'):\n    pass\n"
        self.assertIn("MT026", codes(src))

    def test_patch_where_used_ok(self):
        src = "with patch('app.service.datetime'):\n    pass\n"
        self.assertNotIn("MT026", codes(src))

    def test_now_string(self):
        src = "mock_dt.now.return_value = '2024-01-01'\n"
        self.assertIn("MT026", codes(src))

    def test_now_datetime_ok(self):
        src = "mock_dt.now.return_value = datetime(2024, 1, 1)\n"
        self.assertNotIn("MT026", codes(src))


class MockKwargs(unittest.TestCase):
    def test_autospec_kwarg(self):
        self.assertIn("MT027", codes("m = Mock(autospec=True)\n"))

    def test_return_value_typo(self):
        self.assertIn("MT027", codes("m = Mock(return_valu=5)\n"))

    def test_attribute_config_ok(self):
        self.assertNotIn("MT027",
                         codes("m = Mock(status_code=200)\n"))

    def test_real_kwargs_ok(self):
        self.assertNotIn("MT027",
                         codes("m = Mock(return_value=5)\n"))

    def test_unsafe(self):
        self.assertIn("MT037", codes("m = Mock(unsafe=True)\n"))

    def test_safe_ok(self):
        self.assertNotIn("MT037", codes("m = Mock(spec=Client)\n"))

    def test_wraps_with_return_value(self):
        src = "m = Mock(wraps=real_fn, return_value=5)\n"
        self.assertIn("MT034", codes(src))

    def test_wraps_alone_ok(self):
        self.assertNotIn("MT034", codes("m = Mock(wraps=real_fn)\n"))


class ConfigureLevel(unittest.TestCase):
    def test_configure_class(self):
        self.assertIn("MT028", codes("Mock.return_value = 5\n"))

    def test_configure_magic_class(self):
        src = "MagicMock.send.return_value = 5\n"
        self.assertIn("MT028", codes(src))

    def test_configure_instance_ok(self):
        src = "mock_send.return_value = 5\n"
        self.assertNotIn("MT028", codes(src))

    def test_configure_patcher(self):
        src = "patch('app.service.send').return_value = 5\n"
        self.assertIn("MT028", codes(src))

    def test_patched_class_instance_level(self):
        src = ("def test_it():\n"
               "    with patch('app.service.Client') as mc:\n"
               "        mc.fetch.return_value = 5\n")
        self.assertIn("MT029", codes(src))

    def test_patched_class_right_level_ok(self):
        src = ("def test_it():\n"
               "    with patch('app.service.Client') as mc:\n"
               "        mc.return_value.fetch.return_value = 5\n")
        self.assertNotIn("MT029", codes(src))

    def test_patched_function_ok(self):
        src = ("def test_it():\n"
               "    with patch('app.service.fetch') as mf:\n"
               "        mf.return_value = 5\n")
        self.assertNotIn("MT029", codes(src))


class ResetAndOrder(unittest.TestCase):
    def test_assert_after_reset(self):
        src = ("def test_it():\n"
               "    mock_send.reset_mock()\n"
               "    mock_send.assert_not_called()\n")
        self.assertIn("MT030", codes(src))

    def test_reset_run_assert_ok(self):
        src = ("def test_it():\n"
               "    mock_send.reset_mock()\n"
               "    run()\n"
               "    mock_send.assert_called_once()\n")
        self.assertNotIn("MT030", codes(src))

    def test_assert_before_reset_ok(self):
        src = ("def test_it():\n"
               "    mock_send.assert_called_once()\n"
               "    mock_send.reset_mock()\n")
        self.assertNotIn("MT030", codes(src))

    def test_configure_after_assert(self):
        src = ("def test_it():\n"
               "    mock_send.assert_called_once()\n"
               "    mock_send.return_value = 5\n")
        self.assertIn("MT039", codes(src))

    def test_configure_before_assert_ok(self):
        src = ("def test_it():\n"
               "    mock_send.return_value = 5\n"
               "    run()\n"
               "    mock_send.assert_called_once()\n")
        self.assertNotIn("MT039", codes(src))

    def test_reconfigure_and_rerun_ok(self):
        src = ("def test_it():\n"
               "    mock_send.assert_called_once()\n"
               "    mock_send.return_value = 5\n"
               "    run()\n"
               "    mock_send.assert_called()\n")
        self.assertNotIn("MT039", codes(src))


class UnreachableAssert(unittest.TestCase):
    def test_after_return(self):
        src = ("def test_it():\n"
               "    return\n"
               "    mock_send.assert_called_once()\n")
        self.assertIn("MT031", codes(src))

    def test_if_false(self):
        src = ("def test_it():\n"
               "    if False:\n"
               "        mock_send.assert_called_once()\n")
        self.assertIn("MT031", codes(src))

    def test_before_return_ok(self):
        src = ("def test_it():\n"
               "    mock_send.assert_called_once()\n"
               "    return\n")
        self.assertNotIn("MT031", codes(src))


class LocalRebind(unittest.TestCase):
    def test_rebind_open(self):
        src = "def test_it():\n    open = MagicMock()\n"
        self.assertIn("MT035", codes(src))

    def test_rebind_imported_module(self):
        src = ("import requests\n"
               "def test_it():\n"
               "    requests = Mock()\n")
        self.assertIn("MT035", codes(src))

    def test_normal_name_ok(self):
        src = "def test_it():\n    mock_open_file = MagicMock()\n"
        self.assertNotIn("MT035", codes(src))


class CallCountAndMagic(unittest.TestCase):
    def test_always_true_call_count(self):
        src = "assert mock_send.call_count >= 0\n"
        self.assertIn("MT038", codes(src))

    def test_exact_call_count_ok(self):
        src = "assert mock_send.call_count == 2\n"
        self.assertNotIn("MT038", codes(src))

    def test_len_string(self):
        src = "mock_items.__len__.return_value = '3'\n"
        self.assertIn("MT040", codes(src))

    def test_len_negative(self):
        src = "mock_items.__len__.return_value = -1\n"
        self.assertIn("MT040", codes(src))

    def test_len_int_ok(self):
        src = "mock_items.__len__.return_value = 3\n"
        self.assertNotIn("MT040", codes(src))

    def test_iter_number(self):
        src = "mock_items.__iter__.return_value = 42\n"
        self.assertIn("MT040", codes(src))

    def test_iter_list_ok(self):
        src = "mock_items.__iter__.return_value = iter([1, 2])\n"
        self.assertNotIn("MT040", codes(src))

    def test_bool_int(self):
        src = "mock_flag.__bool__.return_value = 1\n"
        self.assertIn("MT040", codes(src))


class SpecAssignment(unittest.TestCase):
    def test_spec_assignment(self):
        src = ("mock_client = Mock(spec=Client)\n"
               "mock_client.typo_attr = 5\n")
        self.assertIn("MT041", codes(src))

    def test_spec_set_assignment_ok(self):
        src = ("mock_client = Mock(spec_set=Client)\n"
               "mock_client.typo_attr = 5\n")
        self.assertNotIn("MT041", codes(src))

    def test_spec_no_assignment_ok(self):
        src = "mock_client = Mock(spec=Client)\nrun(mock_client)\n"
        self.assertNotIn("MT041", codes(src))


class SideEffectExhausted(unittest.TestCase):
    def test_too_many_calls(self):
        src = ("def test_it():\n"
               "    mock_send = Mock(side_effect=[1])\n"
               "    mock_send()\n"
               "    mock_send()\n")
        self.assertIn("MT042", codes(src))

    def test_enough_results_ok(self):
        src = ("def test_it():\n"
               "    mock_send = Mock(side_effect=[1, 2])\n"
               "    mock_send()\n"
               "    mock_send()\n")
        self.assertNotIn("MT042", codes(src))

    def test_assignment_form(self):
        src = ("def test_it():\n"
               "    mock_send.side_effect = [1]\n"
               "    mock_send()\n"
               "    mock_send()\n")
        self.assertIn("MT042", codes(src))


class IteratingMagicMock(unittest.TestCase):
    def test_for_over_magic_mock(self):
        src = ("mock_items = MagicMock()\n"
               "for item in mock_items:\n"
               "    check(item)\n")
        self.assertIn("MT043", codes(src))

    def test_list_of_magic_mock(self):
        src = "mock_items = MagicMock()\nx = list(mock_items)\n"
        self.assertIn("MT043", codes(src))

    def test_configured_iter_ok(self):
        src = ("mock_items = MagicMock()\n"
               "mock_items.__iter__.return_value = iter([1])\n"
               "for item in mock_items:\n"
               "    check(item)\n")
        self.assertNotIn("MT043", codes(src))

    def test_real_list_ok(self):
        src = "items = [1, 2]\nfor item in items:\n    check(item)\n"
        self.assertNotIn("MT043", codes(src))


class CliTests(unittest.TestCase):
    def test_clean_file_exit_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clean.py")
            with open(path, "w") as fh:
                fh.write("x = 1\n")
            rc, out, _ = run_cli([path])
        self.assertEqual(0, rc)
        self.assertIn("0 error(s), 0 warning(s), 0 info", out)

    def test_finding_exit_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.py")
            with open(path, "w") as fh:
                fh.write("mock_send.was_called()\n")
            rc, out, _ = run_cli([path])
        self.assertEqual(1, rc)
        self.assertIn("MT004", out)

    def test_info_only_exit_zero(self):
        rc, out, _ = run_cli(["-"], stdin_text="m = Mock()\n")
        self.assertEqual(0, rc)
        self.assertIn("MT003", out)

    def test_stdin(self):
        rc, out, _ = run_cli(
            ["-"], stdin_text="mock_send.was_called()\n")
        self.assertEqual(1, rc)
        self.assertIn("<stdin>:1:", out)

    def test_missing_file_exit_two(self):
        rc, _, err = run_cli(["/nonexistent/nope.py"])
        self.assertEqual(2, rc)
        self.assertIn("no such file", err)

    def test_directory_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.py"), "w") as fh:
                fh.write("mock_send.was_called()\n")
            with open(os.path.join(tmp, "b.txt"), "w") as fh:
                fh.write("mock_send.was_called()\n")
            rc, out, _ = run_cli([tmp])
        self.assertEqual(1, rc)
        self.assertIn("1 file(s)", out)

    def test_directory_skips_venv_and_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            for sub in (".venv", ".git", "__pycache__"):
                os.makedirs(os.path.join(tmp, sub))
                with open(os.path.join(tmp, sub, "bad.py"),
                          "w") as fh:
                    fh.write("mock_send.was_called()\n")
            with open(os.path.join(tmp, "ok.py"), "w") as fh:
                fh.write("x = 1\n")
            rc, out, _ = run_cli([tmp])
        self.assertEqual(0, rc)
        self.assertIn("1 file(s)", out)

    def test_json_format(self):
        rc, out, _ = run_cli(
            ["--format", "json", "-"],
            stdin_text="mock_send.was_called()\n")
        self.assertEqual(1, rc)
        data = json.loads(out)
        self.assertEqual(1, data["summary"]["error"])
        self.assertEqual("MT004", data["findings"][0]["code"])
        self.assertIn("col", data["findings"][0])

    def test_json_flag(self):
        rc, out, _ = run_cli(
            ["--json", "-"],
            stdin_text="mock_send.was_called()\n")
        self.assertEqual(1, rc)
        self.assertEqual("MT004",
                         json.loads(out)["findings"][0]["code"])

    def test_scan_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.py")
            with open(path, "w") as fh:
                fh.write("def broken(:\n")
            findings = scan_file(path)
        self.assertEqual("MT001", findings[0].code)

    def test_findings_sorted_by_line(self):
        src = ("mock_send.was_called()\n"
               "m = Mock()\n")
        lines = [f.line for f in scan_text(src)]
        self.assertEqual(sorted(lines), lines)

    def test_finding_str_has_line_and_col(self):
        finding = scan_text("def t():\n    mock_send.was_called()\n")[0]
        self.assertIn(":2:5:", str(finding))

    def test_multiple_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name in ("a.py", "b.py"):
                path = os.path.join(tmp, name)
                with open(path, "w") as fh:
                    fh.write("mock_send.was_called()\n")
                paths.append(path)
            rc, out, _ = run_cli(paths)
        self.assertEqual(1, rc)
        self.assertIn("2 file(s), 2 error(s)", out)


if __name__ == "__main__":
    unittest.main()
