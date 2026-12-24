"""A resource in subnets in two zones gets one copy per subnet (issue #313).

An AgentCore code interpreter in VPC mode named its subnets through a for
expression over for_each subnets, inside a module. It was drawn once and the
zone boxes nested inside each other.
"""

from modules import graphmaker, resource_handlers_aws

SUBNET = r"\$\{(aws_subnet\.\w+)"


def test_for_expression_counts_each_instance():
    graph = {
        'module.net.aws_subnet.app["a"]': [],
        'module.net.aws_subnet.app["b"]': [],
        'module.net.aws_subnet.app["c"]': [],
    }
    value = "${[for subnet in aws_subnet.app : subnet.id]}"
    assert graphmaker._count_references(value, SUBNET, graph) == 3
    assert (
        graphmaker._count_references(
            ["${aws_subnet.a.id}", "${aws_subnet.b.id}"], SUBNET, graph
        )
        == 2
    )


def test_module_resources_are_found_by_their_full_address():
    patterns = [
        {
            "resource_types": ["aws_bedrockagentcore_code_interpreter"],
            "trigger_attributes": ["network_configuration"],
            "also_expand_attributes": [],
            "resource_pattern": SUBNET,
            "link_referenced_instances": True,
        }
    ]
    all_resource = {
        "main.tf": [
            {
                "aws_bedrockagentcore_code_interpreter": {
                    "module.sandbox.aws_bedrockagentcore_code_interpreter.vpc": {
                        "network_configuration": [
                            {
                                "vpc_config": [
                                    {
                                        "subnets": "${[for s in aws_subnet.sandbox : s.id]}"
                                    }
                                ]
                            }
                        ]
                    }
                }
            }
        ]
    }
    graph = {
        "module.sandbox.aws_bedrockagentcore_code_interpreter.vpc": [],
        'module.sandbox.aws_subnet.sandbox["az1"]': [],
        'module.sandbox.aws_subnet.sandbox["az2"]': [],
    }
    refs = {}
    found = graphmaker._scan_resources_for_patterns(all_resource, patterns, graph, refs)
    key = "module.sandbox.aws_bedrockagentcore_code_interpreter.vpc"
    assert found[key][0] == 2
    assert graphmaker.find_matching_node_in_graphdict(key, graph, patterns[0]) == [key]
    # Each subnet the for expression names now links to the resource
    graphmaker._link_subnets_to_spanning_resources(graph, refs)
    assert graph['module.sandbox.aws_subnet.sandbox["az1"]'] == [key]
    assert graph['module.sandbox.aws_subnet.sandbox["az2"]'] == [key]


def test_keyed_subnets_each_get_their_own_copy():
    graph = {
        'aws_subnet.app["az1"]~1': ["aws_security_group.app~1"],
        'aws_subnet.app["az2"]~1': ["aws_security_group.app~1"],
        "aws_security_group.app~1": ["aws_instance.web~1"],
        "aws_security_group.app~2": ["aws_instance.web~2"],
        "aws_nat_gateway.one~1": [],
    }
    resource_handlers_aws._spread_copies_over_keyed_subnets(graph)
    assert graph['aws_subnet.app["az1"]~1'] == ["aws_security_group.app~1"]
    assert graph['aws_subnet.app["az2"]~1'] == ["aws_security_group.app~2"]


def test_keyed_subnets_with_distinct_numbers_are_left_alone():
    graph = {
        'aws_subnet.app["az1"]~1': ["aws_instance.web~1"],
        'aws_subnet.app["az2"]~2': ["aws_instance.web~2"],
        "aws_instance.web~1": [],
        "aws_instance.web~2": [],
    }
    before = {k: list(v) for k, v in graph.items()}
    resource_handlers_aws._spread_copies_over_keyed_subnets(graph)
    assert graph == before
