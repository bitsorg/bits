# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The reader and writer of a recipe's YAML header, for the generators of recipe
repositories. Nothing else of bits is offered under this name."""

from bits.utilities import yaml_dump as yamlDump, yaml_load as yamlLoad

__all__ = ["yamlDump", "yamlLoad"]
