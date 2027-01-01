"""Terraform variable and metadata interpreter.

Handles resolution of Terraform variables, locals, data sources, and module outputs.
Processes resource metadata and manages variable substitution across modules.
"""

from typing import Dict, Iterator, List, Any, Optional, Tuple
import modules.fileparser as fileparser
import modules.helpers as helpers
from modules.plan_resolver import (
    resolve_module_ref_from_plan,
    is_hcl_function_suffix,
)
import copy
import sys
import json
import os
import click
import re
from pathlib import Path

# find_replace_values() memo, keyed (value, module). Reset per
# handle_metadata_vars() pass so nothing leaks across CLI runs.
_FRV_CACHE: dict[tuple[str, str], str] = {}
_FRV_STACK: set[tuple[str, str]] = set()
# Cost cap: bound work per attribute so an unresolvable value bails out fast
# instead of hanging (it would otherwise hit the depth>=50 UNKNOWN path anyway).
_FRV_STATE: dict[str, int] = {"calls": 0}
_FRV_MAX_CALLS = 50000
_FRV_MAX_LEN = 20000


def _coerce_output_value(val: Any) -> str:
    """Coerce a Terraform output value to a string for variable substitution."""
    if isinstance(val, str):
        return val
    if isinstance(val, (int, float, bool)):
        return str(val)
    return json.dumps(val)


# "data.aws_availability_zones": ["AZ1", "AZ2", "AZ3"],
DATA_REPLACEMENTS = {
    "data.aws_availability_zones_names": ["us-east-1a", "us-east-1b", "us-east-1c"],
    "data.aws_subnet_ids": ["subnet-a", "subnet-b", "subnet-c"],
    "data.aws_vpc_ids": ["vpc-a", "vpc-b", "vpc-c"],
    "data.aws_security_group_ids": ["sg-a", "sg-b", "sg-c"],
}


def resolve_all_variables(
    tfdata: Dict[str, Any], debug: bool, already_processed: bool
) -> Dict[str, Any]:
    """Resolve all Terraform variables, locals, and module outputs.

    Args:
        tfdata: Terraform data dictionary containing resources and variables
        debug: Enable debug output and logging
        already_processed: Skip variable file processing if already done

    Returns:
        Updated tfdata with all variables resolved
    """
    # Load default variable values and user variable values
    tfdata = get_variable_values(tfdata, already_processed)
    # Create view of locals by module
    tfdata = extract_locals(tfdata)
    # Create metadata view from nested TF file resource attributes
    tfdata = merge_metadata(tfdata)
    # Replace metadata (resource attributes) variables and locals with actual values
    tfdata = handle_metadata_vars(tfdata)
    # Inject parent module variables that are referenced downstream in sub modules
    if "all_module" in tfdata.keys():
        tfdata = inject_module_variables(tfdata)
    # Dump out findings after file scans are complete
    if debug:
        helpers.output_log(tfdata)
    return tfdata


def _output_for_reference(
    output_value: Any, mod: str, eval_string: str, tfdata: Dict[str, Any]
) -> Tuple[Any, bool]:
    """Value of a module output as *eval_string* asks for it, and if it is final."""
    # Module outputs can be object/map/list literals (e.g.
    # `output "vpc" { value = { id = ..., cidr = ... } }`).
    # The wildcard branches below and the str.replace in the caller
    # both require a string, so coerce non-string types
    # to their literal HCL-ish representation.
    if not isinstance(output_value, str):
        output_value = str(output_value)
    if "*.id" not in output_value:
        return output_value, False
    # Handle wildcard ID references
    if "*.id" in eval_string:
        return tfdata["meta_data"][output_value]["count"], True
    # Handle specific array index references
    if "[" in eval_string and "]" in eval_string:
        index = int(helpers.find_between(eval_string, "[", "]").replace(" ", ""))
        resource = (
            helpers.strip_var_curlies(output_value)
            .replace(".*.id", "")
            .replace(".*", "")
            .strip()
        )
        return f"module.{mod}.{resource}[{index}]", True
    return output_value, False


def handle_module_vars(eval_string: str, tfdata: Dict[str, Any]) -> str:
    """Resolve module output variable references.

    Args:
        eval_string: String containing module.name.output reference
        tfdata: Terraform data dictionary

    Returns:
        String with module variable resolved to actual value
    """
    outvalue = ""
    splitlist = eval_string.split(".")
    # Extract output name and module name from reference
    outputname = helpers.find_between(eval_string, splitlist[1] + ".", " ")
    mod = helpers.find_between(eval_string, splitlist[0] + ".", ".")
    # Search through all output files for matching module
    for file in tfdata["all_output"].keys():
        for i in tfdata["all_output"][file]:
            if outputname in i.keys() and helpers.output_file_matches_module(
                file, mod, tfdata
            ):
                outvalue, final = _output_for_reference(
                    i[outputname]["value"], mod, eval_string, tfdata
                )
                if final:
                    break
    # Replace module variable with resolved value
    stringarray = eval_string.split(".")
    if len(stringarray) >= 3:
        modulevar = "module" + "." + stringarray[1] + "." + stringarray[2]
        modulevar = modulevar.strip()
        eval_string = helpers.cleanup_curlies(
            eval_string.replace(modulevar, str(outvalue))
        )
    return eval_string


def _resolve_module_argument(
    key: str, value: Any, module_source: str, tfdata: Dict[str, Any]
) -> Any:
    """Value of one module argument with module and variable references resolved."""
    # Resolve module output references
    if "module." in str(value) and key != "depends_on":
        value = handle_module_vars(str(value), tfdata)
    # Resolve variable references
    if "var." not in str(value):
        return value
    main_variables = tfdata["variable_map"]["main"]
    if not isinstance(value, list):
        return helpers.replace_variables(value, module_source, main_variables, False)
    for i in range(len(value)):
        value[i] = helpers.replace_variables(
            value[i], module_source, main_variables, False
        )
    return value


def _inject_module_arguments(
    module: str, params: Dict[str, Any], tfdata: Dict[str, Any]
) -> None:
    """Add what one module call passes in to that module's variables."""
    module_source = params["source"]
    for key, value in params.items():
        value = _resolve_module_argument(key, value, module_source, tfdata)
        # Add resolved value to variable map for downstream use
        if key != "source" and key != "version":
            tfdata["variable_map"][module][key] = value


def inject_module_variables(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Inject parent module variables into child modules.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with module variables injected
    """
    # Loop through all module definitions
    for module_list in tfdata["all_module"].values():
        for module_items in module_list:
            for module, params in module_items.items():
                _inject_module_arguments(module, params, tfdata)
    return tfdata


def _has_reference(value: str) -> bool:
    """Whether a value still names a variable, local, data source or output."""
    return (
        "var." in value
        or "local." in value
        or "data." in value
        or ("module." in value and not re.search(r"module\.[\w-]+\.aws_", value))
    )


def _resolve_attribute(
    resource: str, key: str, attr_list: Dict[str, Any], tfdata: Dict[str, Any]
) -> str:
    """Resolve the references in one attribute, as far as they can be."""
    value = str(attr_list[key])
    _FRV_STATE["calls"] = 0  # per-attribute budget for the cost cap
    _FRV_STATE["warned"] = 0  # warn at most once per attribute
    if key in ("depends_on", "original_count"):
        return value
    # Iteratively resolve all variable references. A value seen before is
    # either one that no longer changes, or a cycle (e.g. local.A → local.B →
    # local.A), where find_replace_values keeps producing a different string
    # each iteration without ever fully resolving it.
    seen_values: set = set()
    while _has_reference(value):
        if value in seen_values:
            click.echo(
                click.style(
                    f"   WARNING: Cannot fully resolve {resource}.{key}, unresolved references remain",
                    fg="yellow",
                )
            )
            break
        seen_values.add(value)
        # Older debug files record per_team["a"]; variables are
        # filed under the module block's name, per_team
        mod = str(attr_list["module"]).split("[", 1)[0]
        value = find_replace_values(value, mod, tfdata)
    return value


def handle_metadata_vars(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Replace variables in resource metadata with actual values.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with resolved metadata variables
    """
    # Reset memo caches for this pass (shared across all resources/attrs).
    _FRV_CACHE.clear()
    _FRV_STACK.clear()
    # Loop through each resource's metadata attributes
    for resource, attr_list in tfdata["meta_data"].items():
        for key in attr_list:
            # Update metadata with resolved value
            attr_list[key] = _resolve_attribute(resource, key, attr_list, tfdata)
    return tfdata


def replace_data_values(
    found_list: List[str], value: str, tfdata: Dict[str, Any]
) -> str:
    """Replace Terraform data source references with mock values.

    Args:
        found_list: List of data source references found in value
        value: String containing data source references
        tfdata: Terraform data dictionary

    Returns:
        String with data sources replaced by mock values
    """
    initial_value = value
    # Loop through each data source reference
    for d in found_list:
        # Check against known data source replacements
        for search_string, keyvalue in DATA_REPLACEMENTS.items():
            if search_string in d:
                # Return list directly if single data reference
                if (
                    initial_value.startswith("${data.")
                    and len(found_list) == 1
                    and not isinstance(keyvalue, str)
                ):
                    value = keyvalue
                else:
                    value = str(value.replace(d, str(keyvalue)))
        # Mark as unknown if no replacement found
        if value == initial_value:
            value = str(value.replace(d, '"UNKNOWN"'))
    return value


def replace_local_values(
    found_list: List[str], value: str, module: str, tfdata: Dict[str, Any]
) -> str:
    """Replace local variable references with actual values.

    Args:
        found_list: List of local variable references
        value: String containing local references
        module: Module name for variable lookup
        tfdata: Terraform data dictionary

    Returns:
        String with local variables resolved
    """
    # Loop through each local variable reference
    for localitem in found_list:
        # A previous replacement may have resolved to a dict/list (e.g. a
        # map-type variable); stringify so remaining references can still be
        # substituted (GitHub issue #206)
        if not isinstance(value, str):
            value = str(value)
        lookup = helpers.cleanup(localitem.split("local.")[1])
        all_locals = tfdata["all_locals"]
        if not all_locals:
            click.echo(f"    ERROR: Cannot find definition for local var {localitem}")
            sys.exit(1)
        # The local's own module first, then the main module
        if module in all_locals and lookup in all_locals[module].keys():
            module_locals = all_locals[module]
        else:
            module_locals = all_locals.get("main")
        if not module_locals:
            continue
        if lookup in module_locals.keys():
            value = helpers.find_replace(localitem, str(module_locals[lookup]), value)
        else:
            value = value.replace(localitem, "None")
            click.echo(
                f"   WARNING: Cannot resolve {localitem}, assigning empty value in module {module}"
            )
    return value


def _module_output_values(
    mod: str, outputname: str, tfdata: Dict[str, Any]
) -> Iterator[str]:
    """Each value the output files of module *mod* declare for *outputname*."""
    for ofile in tfdata["all_output"].keys():
        if not helpers.output_file_matches_module(ofile, mod, tfdata):
            continue
        for i in tfdata["all_output"][ofile]:
            if outputname in i.keys():
                yield _coerce_output_value(i[outputname]["value"])


def _names_indexed_output(module_var: str) -> bool:
    """Whether a reference is one item of an output, e.g. module.vpc.subnets[0]."""
    return (
        "module." in module_var
        # module.vpc.aws_subnet.x[0] is a resource, not an output
        and not re.search(r"module\.[\w-]+\.aws_", module_var)
        and "[" in module_var
        and "[*]" not in module_var
    )


def _output_has_references(out_val: str, module_var: str) -> bool:
    """Whether an output's value holds references to resolve first."""
    return (
        ("module." in out_val and bool(re.search(r"module\.\w+\.aws_", module_var)))
        or "var." in out_val
        or "local." in out_val
    )


def _substitute_output(
    value: str,
    module_var: str,
    mod: str,
    out_val: str,
    tfdata: Dict[str, Any],
    recursion_depth: int,
) -> str:
    """Put an output's value in place of the reference to it."""
    full_name = f"module.{mod}.{module_var}"
    # Handle specific array index references
    if _names_indexed_output(module_var) and "*.id" in out_val:
        value = value.replace(module_var, full_name)
        value = value.replace(module_var, out_val)
        index = helpers.find_between(module_var, "[", "]").replace(" ", "")
        return helpers.strip_var_curlies(value.replace(".*.id", f"[{index}]")).strip()
    # Recursively resolve if output contains other variables
    if _output_has_references(out_val, module_var):
        return find_replace_values(value, mod, tfdata, recursion_depth + 1)
    # Direct replacement with output value
    if full_name not in value:
        value = value.replace(module_var, full_name)
    value = value.replace(module_var, out_val)
    value = helpers.remove_terraform_functions(value)
    return helpers.cleanup_curlies(value).strip()


def _plan_value_or_unknown(
    value: str, module_var: str, module: str, tfdata: Dict[str, Any]
) -> str:
    """Resolve a reference no output file answers from the plan, or mark it."""
    # Try plan-based fallback (terraform plan JSON has resolved values)
    plan_value = resolve_module_ref_from_plan(module_var, tfdata)
    if plan_value is not None:
        return value.replace(module_var, plan_value)
    if is_hcl_function_suffix(module_var):
        # False-positive regex match on HCL builtin (tomap/flatten/for/...);
        # leave value alone and don't warn.
        return value
    click.echo(
        f"   WARNING: Cannot resolve {module_var}, assigning UNKNOWN value in module {module}"
    )
    return value.replace(module_var, '"UNKNOWN"')


def replace_module_vars(
    found_list: List[str],
    value: str,
    module: str,
    tfdata: Dict[str, Any],
    recursion_depth: int = 0,
) -> str:
    """Replace module output references with actual values.

    Args:
        found_list: List of module variable references
        value: String containing module references
        module: Current module name
        tfdata: Terraform data dictionary
        recursion_depth: Current recursion depth to prevent infinite loops

    Returns:
        String with module variables resolved
    """
    # Loop through each module variable reference
    for module_var in found_list:
        if "module." not in value:
            continue
        outputname = helpers.find_between(
            module_var, module_var.split(".")[1] + ".", " "
        )
        oldvalue = value
        mod = value.split("module.")[1].split(".")[0]
        for out_val in _module_output_values(mod, outputname, tfdata):
            value = _substitute_output(
                value, module_var, mod, out_val, tfdata, recursion_depth
            )
        if value == oldvalue and not re.search(r"module\.[\w-]+\.aws_", module_var):
            value = _plan_value_or_unknown(value, module_var, module, tfdata)
        # Clean up wildcard ID references
        if "[" in value and "*.id" in value:
            value = (value.replace(".*.id", "")).strip()
    return value


def _object_attribute_text(obj: Dict[str, Any], key: str) -> str:
    """One attribute of an object variable as text, strings in quotes."""
    keyvalue = obj[key] if key in obj.keys() else obj
    if isinstance(keyvalue, str) and not keyvalue.startswith(("[", "{")):
        return f'"{keyvalue}"'
    return str(keyvalue)


def _other_module_with(
    lookup: str, module: str, variable_map: Dict[str, Any]
) -> Optional[str]:
    """Module whose variables mention *lookup*, the current one if it does."""
    module_list = helpers.list_of_parents(variable_map, lookup)
    if module in module_list:
        return module
    return module_list[0] if module_list else None


def _substitute_known_var(
    value: str,
    varitem: str,
    lookup: str,
    varobject_found_list: List[str],
    module_variables: Dict[str, Any],
) -> str:
    """Put a variable's value from its own module in place of the reference."""
    known = module_variables[lookup]
    # Handle object-type variables (e.g., var.config.key)
    object_references = [item for item in varobject_found_list if lookup in item]
    if object_references:
        varitem = object_references[-1]
    if value.count(lookup) >= 2:
        return value.replace(varitem, str(known) + " ", 1)
    if object_references and isinstance(known, dict):
        # Extract key from object variable
        attribute = _object_attribute_text(known, varitem.split(".")[2])
        return value.replace(varitem, attribute, 1)
    if object_references and known != "":
        return value.replace(varitem, str(known) + " ", 1)
    # Handle simple variable replacement
    replacement_value = str(known)
    if '"' not in replacement_value and not replacement_value.startswith("["):
        replacement_value = f'"{replacement_value}"'
    return value.replace(varitem, replacement_value, 1)


def _substitute_listed_var(
    value: str, varitem: str, lookup: str, module: str, tfdata: Dict[str, Any]
) -> Any:
    """Use the value of a variable no module holds, or stop if it has none."""
    if lookup in tfdata["variable_list"]:
        replacement = tfdata["variable_list"][lookup]
        if value.strip() == varitem:
            # Whole value is this reference; keep the raw object
            value = replacement
        else:
            value = value.replace(varitem, str(replacement), 1)
    if not value:
        click.echo(
            click.style(
                f"\nWARNING: No variable value supplied for {varitem} but it is referenced in module {module} ",
                fg="white",
                bold=True,
            )
        )
        click.echo(
            "Consider passing a valid Terraform .tfvars variable file with the --varfile parameter\n"
        )
        sys.exit(1)
    return value


def replace_var_values(
    found_list: List[str],
    varobject_found_list: List[str],
    value: str,
    module: str,
    tfdata: Dict[str, Any],
) -> str:
    """Replace variable references with actual values.

    Args:
        found_list: List of simple variable references
        varobject_found_list: List of object-type variable references
        value: String containing variable references
        module: Module name for variable lookup
        tfdata: Terraform data dictionary

    Returns:
        String with variables resolved to actual values
    """
    module = module or "main"
    # Loop through each variable reference
    for varitem in found_list:
        # A previous replacement may have resolved to a dict/list (e.g. a
        # map-type variable); stringify so remaining references can still be
        # substituted (GitHub issue #206)
        if not isinstance(value, str):
            value = str(value)
        # Extract variable name from reference
        lookup = varitem.lower().split("var.")[1]
        lookup = lookup.replace("}", "").replace(" ", "").replace(".", "")
        variable_map = tfdata["variable_map"]
        if module not in variable_map:
            return value
        # Check if variable exists in current module and is resolved
        if lookup in variable_map[module].keys():
            if "var." + lookup in str(variable_map[module][lookup]):
                # Variable exists but still contains unresolved references
                return helpers.find_replace(varitem, '"UNKNOWN"', value)
            value = _substitute_known_var(
                value, varitem, lookup, varobject_found_list, variable_map[module]
            )
            continue
        # Search parent modules for variable
        module_name = _other_module_with(lookup, module, variable_map)
        if module_name is not None:
            return value.replace(varitem, str(variable_map[module_name].get(lookup)), 1)
        # Variable not found in any module
        value = _substitute_listed_var(value, varitem, lookup, module, tfdata)
    return value


def find_replace_values(
    varstring: str, module: str, tfdata: Dict[str, Any], recursion_depth: int = 0
) -> str:
    """Find and replace all variable types in a string.

    Args:
        varstring: String containing variable references
        module: Module name for variable lookup
        tfdata: Terraform data dictionary
        recursion_depth: Current recursion depth to prevent infinite loops

    Returns:
        String with all variables resolved
    """
    # Check for infinite loop - prevent excessive recursion
    if recursion_depth >= 50:
        click.echo(
            f"   WARNING: Cannot resolve variable after 50 iterations: {varstring}"
        )
        return "UNKNOWN"

    # Memoize + guard re-entrant resolution FIRST, so cache hits and re-entrant
    # calls are free and do NOT consume the cost budget below. replace_module_vars
    # re-runs this on the WHOLE string once per nested ref -> O(refs**depth) and
    # hangs on large stacks; memoizing (value, module) and short-circuiting
    # re-entrant identical calls makes it ~linear. Resolution is a pure function
    # of (value, module) here, so caching is safe.
    _cache_key = (str(varstring), str(module))
    if _cache_key in _FRV_CACHE:
        return _FRV_CACHE[_cache_key]
    if _cache_key in _FRV_STACK:  # already resolving this exact string; can't progress
        return str(varstring)

    # Cost cap: bound per-attribute work so a value the resolver can never fully
    # resolve bails out in bounded time (it would otherwise reach the
    # recursion_depth>=50 UNKNOWN path). Warn once per attribute if hit, so real
    # stacks tripping the guard are visible.
    _FRV_STATE["calls"] += 1
    if _FRV_STATE["calls"] > _FRV_MAX_CALLS or len(str(varstring)) > _FRV_MAX_LEN:
        if not _FRV_STATE.get("warned"):
            click.echo(
                click.style(
                    f"   WARNING: variable resolver hit its cost cap "
                    f"(calls>{_FRV_MAX_CALLS} or len>{_FRV_MAX_LEN}); leaving "
                    f"'{str(varstring)[:60]}' partially resolved.",
                    fg="yellow",
                )
            )
            _FRV_STATE["warned"] = 1
        return str(varstring)

    _FRV_STACK.add(_cache_key)
    try:
        # Regex string matching to create lists of different variable markers
        value = helpers.strip_var_curlies(str(varstring))
        var_found_list = re.findall(r"var\.[A-Za-z0-9_\-]+", value)
        data_found_list = re.findall(r"data\.[A-Za-z0-9_\-\.\[\]]+", value)
        varobject_found_list = re.findall(
            r"var\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", value
        )
        local_found_list = re.findall(r"local\.[A-Za-z0-9_\-\.\[\]]+", value)
        modulevar_found_list = [
            m.rstrip("[") for m in re.findall(r"module\.[A-Za-z0-9_\-\.\[\]]+", value)
        ]
        # Replace found variable strings with actual values in order
        value = replace_data_values(data_found_list, value, tfdata)
        value = replace_module_vars(
            modulevar_found_list, value, module, tfdata, recursion_depth
        )
        value = replace_var_values(
            var_found_list, varobject_found_list, value, module, tfdata
        )
        value = replace_local_values(local_found_list, value, module, tfdata)
    finally:
        # Always clear the in-progress marker, even on exception, so a raised
        # error never leaves a stale entry that poisons later resolutions.
        _FRV_STACK.discard(_cache_key)
    value = value if isinstance(value, str) else str(value)
    _FRV_CACHE[_cache_key] = value
    return value


def extract_locals(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Extract and organize local variables by module.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with locals organized by module
    """
    module_locals = dict()
    # Flatten nested locals structure and organize by module
    if not tfdata.get("all_locals"):
        tfdata["all_locals"] = {}
        return tfdata
    # Process each file's local variables
    for file, localvarlist in tfdata["all_locals"].items():
        # Extract module name from filename
        if ";" in file:
            modname = file.split(";")[1]
        else:
            modname = "main"
        # Merge locals for each module
        for local in localvarlist:
            if module_locals.get(modname):
                module_locals[modname] = {**module_locals[modname], **local}
            else:
                module_locals[modname] = local
    tfdata["all_locals"] = module_locals
    return tfdata


def prefix_module_names(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Add module prefix to resource names within modules.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with module-prefixed resource names
    """
    for file, resourcelist in dict(tfdata["all_resource"]).items():
        callers = _module_calls_for_file(file, tfdata.get("module_source_dict", {}))
        if not callers:
            continue
        # A module folder called several times holds its resources once, so
        # every call gets its own copy (issue #295). Before, only the first
        # call got them and the others had no references to link with.
        new_list = []
        for elementdict in resourcelist:
            if all(
                "module." in name for value in elementdict.values() for name in value
            ):
                new_list.append(elementdict)  # already prefixed
                continue
            for module_name in callers:
                new_list.append(
                    {
                        resource_type: {
                            (
                                name
                                if "module." in name
                                else f"module.{module_name}.{resource_type}.{name}"
                            ): copy.deepcopy(attrs)
                            for name, attrs in value.items()
                        }
                        for resource_type, value in elementdict.items()
                    }
                )
        tfdata["all_resource"][file] = new_list
    return tfdata


def _module_calls_for_file(file: str, module_source_dict: Dict[str, str]) -> List[str]:
    """Names of the module calls whose source folder holds *file*.

    Only the most specific folder counts, so a file in ``modules/bucket_logs``
    or ``modules/bucket/inner`` does not also count as ``modules/bucket``.
    """
    file_path = os.path.normpath(str(file))
    matches = {}
    for module_name, module_path in module_source_dict.items():
        folder = os.path.normpath(str(module_path))
        if folder + os.sep in file_path:
            matches[module_name] = len(folder)
    if not matches:
        return []
    longest = max(matches.values())
    return [name for name, length in matches.items() if length == longest]


def show_error(
    mod: str, resource: str, eval_string: str, exp: str, tfdata: Dict[str, Any]
) -> Dict[str, Any]:
    """Display error message and update metadata with error info.

    Args:
        mod: Module name
        resource: Resource name
        eval_string: Expression that caused error
        exp: Exception message
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with error information
    """
    click.echo(
        f"    ERROR: {mod} : {resource} count = 0 (Error in calling function {exp}))"
    )
    tfdata["meta_data"][resource]["count"] = 0
    tfdata["meta_data"][resource]["ERROR_count"] = eval_string
    return tfdata


def handle_implied_resources(
    item: Dict[str, Any],
    resource_type: str,
    resource_name: str,
    tfdata: Dict[str, Any],
    meta_data: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Add implied resources based on resource attributes.

    Args:
        item: Resource item dictionary
        resource_type: Type of resource
        resource_name: Name of resource
        tfdata: Terraform data dictionary
        meta_data: Resource metadata dictionary

    Returns:
        Tuple of updated meta_data and tfdata
    """
    # Check if Cloudwatch is present in policies and create node for Cloudwatch service if found
    if resource_type == "aws_iam_policy":
        if "logs:" in item[resource_type][resource_name]["policy"][0]:
            if not "aws_cloudwatch_log_group.logs" in tfdata["node_list"]:
                tfdata["node_list"].append("aws_cloudwatch_log_group.logs")
                tfdata["graphdict"]["aws_cloudwatch_log_group.logs"] = []
            meta_data["aws_cloudwatch_log_group.logs"] = item[resource_type][
                resource_name
            ]
    return meta_data, tfdata


def handle_numbered_nodes(
    resource_node: str, tfdata: Dict[str, Any], meta_data: Dict[str, Any]
) -> Dict[str, Any]:
    """Handle resources with count/for_each that create numbered nodes.

    Args:
        resource_node: Resource node name with bracket notation
        tfdata: Terraform data dictionary
        meta_data: Resource metadata dictionary

    Returns:
        Updated meta_data with numbered node information
    """
    # Determine count by number of objects created by Terraform
    # Cut at the resource's own index, not the first "[": in
    # module.per_team["a"].x.y[0] that would match every resource of the
    # module call and overwrite their metadata with this one's (issue #294)
    all_matching_list = helpers.find_all_resources_containing(
        tfdata["node_list"], helpers.without_own_index(resource_node) + "["
    )
    if not all_matching_list:
        return meta_data
    resource_count = len(all_matching_list)
    # Copy metadata to each numbered instance
    for actual_name in all_matching_list:
        import copy

        meta_data[actual_name] = copy.deepcopy(meta_data[resource_node])
        meta_data[actual_name]["count"] = resource_count
    return meta_data


def without_module_keys(node: str) -> str:
    """Drop for_each keys and count indexes from a node's module calls.

    ``module.per_team["a"].aws_s3_bucket.this[0]`` ->
    ``module.per_team.aws_s3_bucket.this[0]``. The resource's own index stays.
    """
    parts = helpers._address_parts(node)
    i = 0
    while i + 2 < len(parts) and parts[i] == "module":
        parts[i + 1] = parts[i + 1].split("[", 1)[0]
        i += 2
    return ".".join(parts)


def parse_resource_node(resource_node: str) -> Tuple[str, str]:
    """Split a node into its type and name, leaving out any module calls."""
    parts = resource_node.split(".")
    while len(parts) > 2 and parts[0] == "module":
        parts = parts[2:]
    return parts[0], ".".join(parts[1:])


def _blocks_named(
    resource_type: str, name: str, tfdata: Dict[str, Any]
) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Each element of all_resource that holds a block of this name, by file."""
    for file, resource_list in tfdata["all_resource"].items():
        for item in resource_list:
            if name in item.get(resource_type, {}):
                yield str(file), item


def _file_in_module(file: str, module: str, tfdata: Dict[str, Any]) -> bool:
    """Whether a source file belongs to the module call *module*."""
    return (
        helpers.output_file_matches_module(file, module, tfdata)
        or f"{os.sep}modules{os.sep}{module}{os.sep}" in file
    )


def find_resource_in_all_resource(
    resource_type: str, base_name: str, resource_node: str, tfdata: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Find the source block a resource was declared with.

    Looks at every block before settling for a weaker match, so a resource
    never gets the attributes of a neighbour that merely comes first (issue
    #359). In order:

    1. the full address, as prefix_module_names() writes it for local modules;
    2. the same, from the innermost module call only (nested modules);
    3. the bare name, in a file of the resource's own module (remote modules
       keep bare names), then in any file.

    Returns:
        The element of all_resource holding the block and its key there, or
        (None, None) when the source has no such block.
    """
    address = helpers.without_own_index(resource_node)
    parts = address.split(".")
    calls = [i for i, part in enumerate(parts[:-2]) if part == "module"]
    innermost = ".".join(parts[calls[-1] :]) if calls else address
    module = parts[calls[-1] + 1] if calls else ""

    for wanted in dict.fromkeys((address, innermost)):
        for _, item in _blocks_named(resource_type, wanted, tfdata):
            return item, wanted
    bare = list(_blocks_named(resource_type, base_name, tfdata))
    for file, item in bare:
        if module and _file_in_module(file, module, tfdata):
            return item, base_name
    return (bare[0][1], base_name) if bare else (None, None)


def _without_empty_values(attributes: Dict[str, Any]) -> Dict[str, Any]:
    """Drop empty and not-yet-known values, which add no info and clutter."""
    return {
        k: v
        for k, v in attributes.items()
        if v is not True and v not in ("", {}, [], None)
    }


def _add_source_attributes(
    resource_node: str,
    source_attributes: Dict[str, Any],
    tfdata: Dict[str, Any],
    meta_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge a resource's .tf attributes over the ones from the plan."""
    if resource_node not in tfdata["original_metadata"]:
        print("Key is not in container: ", resource_node)
        return meta_data
    omd = dict(tfdata["original_metadata"][resource_node])
    # Instances of one module call share this .tf element, so
    # give each its own copy of the nested blocks
    md = copy.deepcopy(source_attributes)
    if md.get("count"):
        md["original_count"] = str(md["count"])
    omd.update(md)
    meta_data[resource_node] = _without_empty_values(omd)
    if "~" in resource_node or meta_data[resource_node].get("count"):
        meta_data = handle_numbered_nodes(resource_node, tfdata, meta_data)
    return meta_data


def merge_metadata(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extract resource attributes from raw Terraform source code and merge with attributes from terraform plan.
    Required so that relationships between resources can be accurately mapped by revealing attributes with original variable names,
    that often point to other resources once resolved.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with meta_data keys populated
    """
    meta_data = dict()
    click.echo(click.style(f"\nProcessing resources..", fg="white", bold=True))
    if not tfdata.get("all_resource"):
        click.echo(
            click.style("\nWARNING: Unable to find any resources", fg="red", bold=True)
        )
        tfdata["all_resource"] = {}
        tfdata["meta_data"] = {}
        return tfdata

    for resource_node in tfdata["node_list"]:
        click.echo(f"   {resource_node}")
        # The .tf files hold one copy per module call, with no instance keys,
        # so look up module.per_team["a"].x as module.per_team.x (issue #295)
        lookup_node = without_module_keys(resource_node)
        resource_type, resource_name = parse_resource_node(lookup_node)
        base_name = resource_name.split("[")[0] if resource_name else ""
        item, actual_key = find_resource_in_all_resource(
            resource_type, base_name, lookup_node, tfdata
        )
        if item:
            meta_data, tfdata = handle_implied_resources(
                item, resource_type, actual_key, tfdata, meta_data
            )
            meta_data = _add_source_attributes(
                resource_node, item[resource_type][actual_key], tfdata, meta_data
            )
            tfdata["meta_data"] = meta_data
        elif resource_node in tfdata["original_metadata"]:
            # No source block to read (a generated or unparsed file): the
            # plan's own values, not those of some other resource
            meta_data[resource_node] = _without_empty_values(
                tfdata["original_metadata"][resource_node]
            )
            tfdata["meta_data"] = meta_data
    return tfdata


def _default_value(declaration: Dict[str, Any]) -> Any:
    """Default of a variable block, strings in quotes, "" when it has none."""
    if "default" not in declaration:
        return ""
    default = declaration["default"]
    return f'"{default}"' if isinstance(default, str) else default


def _add_variable_defaults(
    tfdata: Dict[str, Any], var_data: Dict[str, Any], var_mappings: Dict[str, Any]
) -> None:
    """Record the default of every variable the source files declare."""
    module_folders = tfdata.get("module_source_dict") or {}
    for var_source_file, var_list in tfdata["all_variable"].items():
        source = {"source_dir": str(Path(var_source_file).parent)}
        # Map variables to their modules
        matching = [
            m for m, folder in module_folders.items() if folder in str(var_source_file)
        ]
        declarations = [pair for item in var_list for pair in item.items()]
        for var_name, declaration in declarations:
            var_value = _default_value(declaration)
            var_data[var_name.lower()] = var_value
            # Add to main module if no module match
            if not matching:
                var_mappings.setdefault("main", dict(source))[var_name] = var_value
            # Add to matched modules
            for mod in matching:
                mod_variables = var_mappings.setdefault(mod, dict(source))
                mod_variables[var_name.lower()] = var_value


def _add_module_arguments(
    tfdata: Dict[str, Any], var_data: Dict[str, Any], var_mappings: Dict[str, Any]
) -> None:
    """Record what each module call passes in, over the module's own defaults."""
    for modulelist in tfdata["all_module"].values():
        for module in modulelist:
            for mod, params in module.items():
                for variable in params:
                    var_data[variable] = params[variable]
                    var_mappings.setdefault(mod, {})[variable] = params[variable]


def _add_varfile_values(
    tfdata: Dict[str, Any],
    already_processed: bool,
    var_data: Dict[str, Any],
    var_mappings: Dict[str, Any],
) -> None:
    """Override defaults with user-supplied varfile values.

    Values captured at parse time (varfile_values) take priority so replaying
    a --debug tfdata.json works without the original .tfvars files on disk.
    """
    varfile_values = tfdata.get("varfile_values")
    if varfile_values is None and not already_processed:
        # Older debug dumps / direct callers: read varfiles from disk
        varfile_values = fileparser.load_varfile_values(tfdata.get("varfile_list", []))
    for uservar, uservalue in (varfile_values or {}).items():
        var_data[uservar.lower()] = uservalue
        var_mappings.setdefault("main", {})[uservar.lower()] = uservalue


def get_variable_values(
    tfdata: Dict[str, Any], already_processed: bool
) -> Dict[str, Any]:
    """Load and organize all Terraform variable values.

    Args:
        tfdata: Terraform data dictionary
        already_processed: Skip varfile processing if already done

    Returns:
        Updated tfdata with variable_list and variable_map populated
    """
    click.echo(
        click.style(
            f"\nProcessing variables..",
            fg="white",
            bold=True,
        )
    )
    if not tfdata.get("all_variable"):
        tfdata["all_variable"] = dict()
    var_data: Dict[str, Any] = dict()
    var_mappings: Dict[str, Any] = dict()
    _add_variable_defaults(tfdata, var_data, var_mappings)
    # Add module parameters as variables
    if tfdata.get("module_source_dict"):
        _add_module_arguments(tfdata, var_data, var_mappings)
    if tfdata["all_variable"]:
        _add_varfile_values(tfdata, already_processed, var_data, var_mappings)
    # Store results in tfdata
    tfdata["variable_list"] = var_data
    tfdata["variable_map"] = var_mappings

    return tfdata
