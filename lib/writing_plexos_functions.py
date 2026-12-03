"""PLEXOS row builders (refactored in Stage 3).

Every PLEXOS Properties row is made by prop(); every Memberships row by membership().
The builders below are a few lines each, on top of those two. Used by step3_build_plexos.py.
"""
import datetime as dt

# =============================================================================
# SETTINGS
# =============================================================================
SCENARIO = "AE Constraints"
MEMO = "AE con. MMS " + dt.date.today().strftime("%b%y")   # e.g. "AE con. MMS Nov26"
CONSTRAINT_CATEGORY = "MMS constraints"      # PLEXOS category of the constraint objects
PENALTY_PRICE = 600000
DATA_FILE = "AE Constraint RHS"              # PLEXOS data file holding the RHS profiles
INCLUDE_IN_MT = "No"
INCLUDE_IN_ST = "Yes"
SNOWY_PUMP_DUID = "SNOWYP"                   # MMS pump load on Tumut 3 ...
SNOWY_PUMP_OBJECTS = ["TUMUT3_01", "TUMUT3_02", "TUMUT3_03"]   # ... is three PLEXOS pump units
FACTOR_TOLERANCE = 0.01                      # factors within 1% of each other count as "the same"

MEMBERSHIP_COLUMNS = ["Collection", "Parent Name", "Child Name", "Parent Category", "Child Category"]
PROPERTY_COLUMNS = ["Collection", "Parent Object", "Child Object", "Property Name", "Value", "Data File",
                    "Units", "Band", "Date From", "Date To", "Timeslice", "Action", "Expression",
                    "Scenario", "Memo", "Category"]

# =============================================================================
# THE TWO BASIC ROWS
# =============================================================================
def prop(collection, parent, child, name, value, units, category, data_file=""):
    """One row of the PLEXOS Properties file (all 16 columns)."""
    return {
        "Collection": collection, "Parent Object": parent, "Child Object": child,
        "Property Name": name, "Value": value, "Data File": data_file, "Units": units,
        "Band": 1, "Date From": "", "Date To": "", "Timeslice": "", "Action": "=",
        "Expression": "", "Scenario": SCENARIO, "Memo": MEMO, "Category": category,
    }


def membership(collection, parent, parent_cat, child):
    """One row of the PLEXOS Memberships file (5 columns)."""
    return {
        "Collection": collection, "Parent Name": parent, "Parent Category": parent_cat,
        "Child Name": child, "Child Category": CONSTRAINT_CATEGORY,
    }


# =============================================================================
# LEFT-HAND-SIDE TERMS. Each returns (list of membership rows, list of property rows)
# =============================================================================
def generator_rows(constraint, plexos_object, category, factor):
    collection = "Generator.Constraints"
    return ([membership(collection, plexos_object, category, constraint)],
            [prop(collection, plexos_object, constraint, "Generation Coefficient", factor, "MW", category)])


def battery_rows(constraint, plexos_object, category, g):
    """A battery is ONE PLEXOS object: Generation Coefficient g and Load Coefficient -g."""
    collection = "Battery.Constraints"
    return ([membership(collection, plexos_object, category, constraint)],
            [prop(collection, plexos_object, constraint, "Generation Coefficient", g, "MW", category),
             prop(collection, plexos_object, constraint, "Load Coefficient", -g, "MW", category)])


def pump_load_rows(constraint, plexos_object, category, factor):
    # A pump is a positive consumption in MMS, so its factor is written as it is (not negated)
    collection = "Generator.Constraints"
    return ([membership(collection, plexos_object, category, constraint)],
            [prop(collection, plexos_object, constraint, "Pump Load Coefficient", factor, "MW", category)])


def snowy_pump_rows(constraint, factor):
    """The Snowy pump special case: one MMS load, three PLEXOS pump units, each with the full factor."""
    memberships, properties = [], []
    for plexos_object in SNOWY_PUMP_OBJECTS:
        m, p = pump_load_rows(constraint, plexos_object, "GEN", factor)
        memberships += m
        properties += p
    return memberships, properties


def line_rows(constraint, line_name, factor, category="IC"):
    collection = "Line.Constraints"
    return ([membership(collection, line_name, category, constraint)],
            [prop(collection, line_name, constraint, "Flow Coefficient", factor, "MW", category)])


# =============================================================================
# FACTOR RULES
# =============================================================================
def pick_factor(factors):
    """Several MMS DUIDs can feed one PLEXOS object. Use the first factor; return (factor, problem).

    problem is "" if all the factors agree (within FACTOR_TOLERANCE), otherwise a short text.
    """
    biggest = max(abs(f) for f in factors)
    if max(factors) - min(factors) > FACTOR_TOLERANCE * biggest:
        return factors[0], f"factors differ: {sorted(set(round(f, 4) for f in factors))}"
    return factors[0], ""


def battery_generation_coefficient(gen_factors, load_factors):
    """Generation Coefficient g for one battery (the Load Coefficient is then -g). Returns (g, problem).

    gen_factors:  factors of the battery's generator or bidirectional DUIDs in this constraint
    load_factors: factors of its load DUIDs (a load's target is positive consumption in MMS,
                  so a load factor should be the opposite sign of the generator factor)
    """
    problem = ""
    if gen_factors:
        g, problem = pick_factor(gen_factors)
        if load_factors and abs(load_factors[0] + g) > FACTOR_TOLERANCE * abs(g):
            problem = (problem + "; " if problem else "") + f"load factor {load_factors[0]} is not -(generator factor {g})"
    else:
        g = -load_factors[0]       # load DUID only
    return g, problem


# =============================================================================
# CONSTRAINT-LEVEL PROPERTIES
# =============================================================================
def add_general_property(rows, constraint, sense):
    """Append Sense and the MT/ST schedule switches. sense comes from GENCONDATA.CONSTRAINTTYPE."""
    for name, value in [("Sense", sense), ("Include in MT Schedule", INCLUDE_IN_MT), ("Include in ST Schedule", INCLUDE_IN_ST)]:
        rows.append(prop("Constraints", "NEM", constraint, name, value, "-", CONSTRAINT_CATEGORY))
    return rows


def add_RHS_property(rows, constraint):
    """Append RHS (value 0, profile from the data file on the same row), RHS Constant 0 and the penalty price."""
    rows.append(prop("Constraints", "NEM", constraint, "RHS", 0, "-", CONSTRAINT_CATEGORY, data_file=DATA_FILE))
    rows.append(prop("Constraints", "NEM", constraint, "RHS Constant", 0, "-", CONSTRAINT_CATEGORY))
    rows.append(prop("Constraints", "NEM", constraint, "Penalty Price", PENALTY_PRICE, "-", CONSTRAINT_CATEGORY))
    return rows
