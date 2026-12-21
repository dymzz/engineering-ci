"""One Vulture name whose callers still exist and whose body is owned elsewhere.

``engineering_ci.expected_checks._parse_profile_obligations`` accepts
``weaver_rule`` because current callers pass it, and the #184 Stage 02 plan
still passes it. The function body does not read it. Changing that contract
belongs to #184. This module only keeps the confidence-80 scan precise.
"""


def _keep_expected_contract_parameter(weaver_rule):
    return weaver_rule
