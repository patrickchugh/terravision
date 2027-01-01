import unittest, sys, os
from unittest.mock import patch, MagicMock

parent_dir = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.append(parent_dir)

from modules.interpreter import (
    extract_locals,
    find_replace_values,
    get_variable_values,
    replace_data_values,
    replace_local_values,
    replace_var_values,
    handle_implied_resources,
    handle_numbered_nodes,
    handle_module_vars,
)


class TestVarfileValuesReplay(unittest.TestCase):
    """Varfile overrides captured in varfile_values must be re-applied when
    replaying a --debug tfdata.json without the original .tfvars files."""

    def _tfdata(self):
        return {
            "all_variable": {
                "variables.tf": [
                    {"region": {"default": "us-east-1"}},
                    {"vpc_config": {}},
                ]
            },
            # Paths from another machine; must never be opened on replay
            "varfile_list": [r"C:\Users\other\terraform.tfvars"],
            "varfile_values": {
                "region": "uksouth",
                "vpc_config": {"cidr": "10.0.0.0/16"},
            },
        }

    def test_overrides_applied_on_replay(self):
        result = get_variable_values(self._tfdata(), already_processed=True)
        self.assertEqual(result["variable_list"]["region"], "uksouth")
        self.assertEqual(
            result["variable_map"]["main"]["vpc_config"],
            {"cidr": "10.0.0.0/16"},
        )

    def test_overrides_applied_on_normal_run_without_disk_access(self):
        result = get_variable_values(self._tfdata(), already_processed=False)
        self.assertEqual(result["variable_list"]["region"], "uksouth")

    def test_old_dump_without_varfile_values_keeps_defaults(self):
        tfdata = self._tfdata()
        del tfdata["varfile_values"]
        result = get_variable_values(tfdata, already_processed=True)
        self.assertEqual(result["variable_list"]["region"], '"us-east-1"')


class TestReplaceVarValuesNonString(unittest.TestCase):
    """Regression: issue #206 - a map-type variable resolved mid-loop turns
    value into a dict, and the next iteration crashed on value.count()."""

    def _tfdata(self):
        return {
            "variable_map": {"main": {"region": "uksouth"}},
            "variable_list": {"vpc_config": {"cidr": "10.0.0.0/16"}},
        }

    def test_dict_variable_followed_by_second_var_does_not_crash(self):
        # First ref resolves wholesale to a dict, second ref used to raise
        # AttributeError: 'dict' object has no attribute 'count'
        result = replace_var_values(
            ["var.vpc_config", "var.region"],
            [],
            "var.vpc_config var.region",
            "main",
            self._tfdata(),
        )
        self.assertIsInstance(result, str)
        self.assertIn("uksouth", result)

    def test_single_dict_variable_returns_raw_value(self):
        # A lone reference resolving to a dict keeps returning the raw
        # object (matches replace_data_values returning raw lists)
        result = replace_var_values(
            ["var.vpc_config"], [], "var.vpc_config", "main", self._tfdata()
        )
        self.assertEqual(result, {"cidr": "10.0.0.0/16"})

    def test_find_replace_values_with_dict_and_local(self):
        # Same crash path via find_replace_values with a trailing local ref
        tfdata = self._tfdata()
        tfdata["all_locals"] = {"main": {"env": "prod"}}
        result = find_replace_values("var.vpc_config local.env", "main", tfdata)
        self.assertIsInstance(result, str)
        self.assertIn("prod", result)


class TestHandleModuleVars(unittest.TestCase):
    """Regression: module outputs that are objects/maps must not crash."""

    def _tfdata(self, output_value):
        return {
            "all_output": {
                "outputs.tf;vpc;": [
                    {"vpc_info": {"value": output_value}},
                ]
            },
            "module_source_dict": {},
            "meta_data": {},
        }

    def test_object_output_value_does_not_crash(self):
        # Reproduces robinbowes' issue #114 multi-cloud TypeError
        tfdata = self._tfdata({"id": "vpc-123", "cidr": "10.0.0.0/16"})
        result = handle_module_vars("module.vpc.vpc_info ", tfdata)
        # Should return a string, not raise TypeError
        self.assertIsInstance(result, str)

    def test_list_output_value_does_not_crash(self):
        tfdata = self._tfdata(["subnet-1", "subnet-2"])
        result = handle_module_vars("module.vpc.vpc_info ", tfdata)
        self.assertIsInstance(result, str)

    def test_string_output_value_still_works(self):
        tfdata = self._tfdata("vpc-123")
        result = handle_module_vars("module.vpc.vpc_info ", tfdata)
        self.assertIsInstance(result, str)
        self.assertIn("vpc-123", result)


class TestExtractLocals(unittest.TestCase):
    def test_extract_locals_empty(self):
        tfdata = {}
        result = extract_locals(tfdata)
        self.assertEqual(result["all_locals"], {})

    def test_extract_locals_main_module(self):
        tfdata = {"all_locals": {"file.tf": [{"var1": "value1"}]}}
        result = extract_locals(tfdata)
        self.assertIn("main", result["all_locals"])
        self.assertEqual(result["all_locals"]["main"]["var1"], "value1")

    def test_extract_locals_with_module(self):
        tfdata = {"all_locals": {"file.tf;mymodule;": [{"var1": "value1"}]}}
        result = extract_locals(tfdata)
        self.assertIn("mymodule", result["all_locals"])


class TestFindReplaceValues(unittest.TestCase):
    def test_find_replace_values_no_vars(self):
        tfdata = {"variable_map": {"main": {}}, "all_locals": {}}
        result = find_replace_values("simple_string", "main", tfdata)
        self.assertEqual(result, "simple_string")

    def test_find_replace_values_with_var(self):
        tfdata = {
            "variable_map": {"main": {"test": "value"}},
            "all_locals": {},
        }
        result = find_replace_values("var.test", "main", tfdata)
        self.assertIsInstance(result, str)


class TestReplaceDataValues(unittest.TestCase):
    def test_replace_data_values_empty(self):
        tfdata = {}
        result = replace_data_values([], "test_value", tfdata)
        self.assertEqual(result, "test_value")

    def test_replace_data_values_with_match(self):
        tfdata = {}
        result = replace_data_values(
            ["data.aws_availability_zones_names"],
            "${data.aws_availability_zones_names}",
            tfdata,
        )
        self.assertIsInstance(result, (str, list))


class TestReplaceLocalValues(unittest.TestCase):
    @patch("modules.interpreter.click.echo")
    def test_replace_local_values_found(self, mock_echo):
        tfdata = {"all_locals": {"main": {"test": "value"}}}
        result = replace_local_values(["local.test"], "local.test", "main", tfdata)
        self.assertIn("value", result)

    @patch("modules.interpreter.click.echo")
    def test_replace_local_values_not_found(self, mock_echo):
        tfdata = {"all_locals": {"main": {}}}
        result = replace_local_values(
            ["local.missing"], "local.missing", "main", tfdata
        )
        self.assertIsInstance(result, str)


class TestHandleImpliedResources(unittest.TestCase):
    def test_handle_implied_resources_iam_policy(self):
        item = {"aws_iam_policy": {"test": {"policy": ["logs:CreateLogGroup"]}}}
        tfdata = {"node_list": [], "graphdict": {}}
        meta_data = {}
        result_meta, result_tfdata = handle_implied_resources(
            item, "aws_iam_policy", "test", tfdata, meta_data
        )
        self.assertIn("aws_cloudwatch_log_group.logs", result_tfdata["node_list"])

    def test_handle_implied_resources_other_type(self):
        item = {"aws_s3_bucket": {"test": {}}}
        tfdata = {"node_list": [], "graphdict": {}}
        meta_data = {}
        result_meta, result_tfdata = handle_implied_resources(
            item, "aws_s3_bucket", "test", tfdata, meta_data
        )
        self.assertEqual(len(result_tfdata["node_list"]), 0)


class TestHandleNumberedNodes(unittest.TestCase):
    def test_handle_numbered_nodes_basic(self):
        tfdata = {"node_list": ["resource[0]", "resource[1]"]}
        meta_data = {"resource[0]": {"attr": "value"}}
        result = handle_numbered_nodes("resource[0]", tfdata, meta_data)
        self.assertIn("resource[0]", result)
        self.assertIn("resource[1]", result)

    def test_handle_numbered_nodes_single(self):
        tfdata = {"node_list": ["resource[0]"]}
        meta_data = {"resource[0]": {"attr": "value"}}
        result = handle_numbered_nodes("resource[0]", tfdata, meta_data)
        self.assertEqual(result["resource[0]"]["count"], 1)


class TestObjectVariables(unittest.TestCase):
    """var.config.key takes one attribute of an object variable."""

    def _resolve(self, value, config):
        tfdata = {"variable_map": {"main": {"config": config}}, "variable_list": {}}
        return replace_var_values(
            ["var.config"], ["var.config.size"], value, "main", tfdata
        )

    def test_attribute_is_quoted(self):
        self.assertEqual(self._resolve("var.config.size", {"size": "big"}), '"big"')

    def test_missing_attribute_gives_the_whole_object(self):
        self.assertEqual(self._resolve("var.config.size", {"a": 1}), "{'a': 1}")

    def test_unresolved_variable_is_unknown(self):
        self.assertEqual(
            self._resolve("var.config.size", "var.config"), '"UNKNOWN".size'
        )


if __name__ == "__main__":
    unittest.main(exit=False)
