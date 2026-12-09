"""Resolve derived quantities before any lecture exporter sees the text."""
from __future__ import annotations

import ast
import re
from fractions import Fraction
from itertools import product

from .evidence import require

ID_PATTERN = r"[a-z][a-z0-9_]{0,31}"
IDENTIFIER = re.compile(ID_PATTERN)
NUMBER = re.compile(r"-?[0-9]{1,18}(?:\.[0-9]{1,12})?")
MARKER = re.compile(rf"\{{\{{calc:({ID_PATTERN})\}}\}}")
PERCENT_UNITS = {"%", "％", "百分比", "百分数", "个百分点", "百分点"}
OPERATIONS = {"add", "subtract", "multiply", "divide", "percent", "percent_difference"}
SCALAR_OPERATORS = {ast.Add: "add", ast.Sub: "subtract", ast.Mult: "multiply", ast.Div: "divide"}
MATH_OR_CODE = re.compile(r"(\${1,2})([^$\n]+)\1|\x60[^\x60\n]*\x60")
NUMERIC_EXPRESSION = re.compile(r"[0-9,.+*/()\- \t%]+")
NUMERIC_MATRIX = re.compile(r"\\begin\{pmatrix\}([0-9.&+\- \t\\]+)\\end\{pmatrix\}")
PLAIN_NUMBER = r"-?[0-9]+(?:\.[0-9]+)?%?"
PLAIN_EQUALITY = re.compile(
    rf"(?<![A-Za-z0-9_.,/])({PLAIN_NUMBER}(?:[ \t]*[+×÷*/−-][ \t]*{PLAIN_NUMBER})+)"
    rf"[ \t]*([=＝≈])[ \t]*({PLAIN_NUMBER}(?:[ \t]*(?:个)?百分点)?|\{{\{{calc:{ID_PATTERN}\}}\}})(?![0-9./%])"
)
POINTS = re.compile(r"\s*(?:个)?百分点")
RESULT_CONNECTOR = re.compile(r"\s*[，,：:]?\s*(?:的(?:分量)?(?:和|结果|组合))?(?:约为|等于|得到|给出|算得|为)\s*")


def _operand(value, results):
    def decimal(text):
        require(isinstance(text, str) and NUMBER.fullmatch(text), "计算输入须为十进制字符串")
        return Fraction(text)

    if isinstance(value, str) and value.startswith("@"):
        return results[value[1:]]
    if isinstance(value, list):
        require(len(value) == 2, "计算区间须提供上下限")
        low, high = map(decimal, value)
        require(low <= high, "计算区间的下限大于上限")
        return low, high
    point = decimal(value)
    return point, point


def _combine(left, right, operation):
    if operation == "add":
        return left[0] + right[0], left[1] + right[1]
    if operation == "subtract":
        return left[0] - right[1], left[1] - right[0]
    if operation == "multiply":
        endpoints = [a * b for a, b in product(left, right)]
    else:
        require(not right[0] <= 0 <= right[1], "计算的除数区间包含零")
        endpoints = [a / b for a, b in product(left, right)]
    return min(endpoints), max(endpoints)


def _display(value, places):
    # Round the exact rational only at display time, using ties to even.
    scale = 10 ** places
    rounded = round(value * scale)
    whole, decimals = divmod(abs(rounded), scale)
    sign = "-" if rounded < 0 else ""
    return f"{sign}{whole}.{decimals:0{places}d}" if places else f"{sign}{whole}"


def _matrix_literal(match):
    rows = [row.split("&") for row in match[1].split(r"\\")]
    if all(len(row) == 1 for row in rows):
        return "(" + ",".join(row[0] for row in rows) + ("," if len(rows) == 1 else "") + ")"
    if len({len(row) for row in rows}) == 1:
        return "(" + ",".join("(" + ",".join(row) + ")" for row in rows) + ",)"
    return match[0]


def _numeric(expression):
    """Read a bounded numeric expression without executing the input."""
    expression = re.sub(r"([0-9]+(?:\.[0-9]+)?)\s*%", r"(\1/100)", expression.strip())
    if len(expression) > 240 or not NUMERIC_EXPRESSION.fullmatch(expression) or "**" in expression or "//" in expression:
        return None
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return None

    def value(node):
        if isinstance(node, ast.Constant):
            literal = ast.get_source_segment(expression, node)
            if literal and NUMBER.fullmatch(literal):
                return Fraction(literal), False
        if isinstance(node, ast.Tuple) and 1 <= len(node.elts) <= 12:
            entries = [value(item) for item in node.elts]
            if all(isinstance(entry, Fraction) for entry, _ in entries):
                return tuple(entry for entry, _ in entries), any(computed for _, computed in entries)
            rows = [entry for entry, _ in entries]
            if all(isinstance(row, tuple) and all(isinstance(cell, Fraction) for cell in row) for row in rows):
                if len({len(row) for row in rows}) == 1:
                    return tuple(rows), any(computed for _, computed in entries)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            operand, computed = value(node.operand)
            if isinstance(node.op, ast.UAdd):
                return operand, computed
            if isinstance(operand, Fraction):
                return -operand, computed
            if isinstance(operand[0], Fraction):
                return tuple(-entry for entry in operand), computed
        if isinstance(node, ast.BinOp) and type(node.op) in SCALAR_OPERATORS:
            left, _ = value(node.left)
            right, _ = value(node.right)
            operation = SCALAR_OPERATORS[type(node.op)]
            if isinstance(left, Fraction) and isinstance(right, Fraction):
                result, _ = _combine((left, left), (right, right), operation)
                return result, True
            if operation == "multiply":
                if isinstance(left, tuple) and isinstance(left[0], Fraction) and isinstance(right, Fraction):
                    return tuple(entry * right for entry in left), True
                if isinstance(right, tuple) and isinstance(right[0], Fraction) and isinstance(left, Fraction):
                    return tuple(left * entry for entry in right), True
                if isinstance(left, tuple) and isinstance(left[0], tuple) and isinstance(right, tuple):
                    require(len(left[0]) == len(right), "讲义矩阵乘法的操作数维数不匹配")
                    if isinstance(right[0], Fraction):
                        return tuple(sum(a * b for a, b in zip(row, right)) for row in left), True
                    columns = tuple(zip(*right))
                    return tuple(tuple(sum(a * b for a, b in zip(row, column)) for column in columns)
                                 for row in left), True
            if isinstance(left, tuple) and isinstance(right, tuple) and operation in ("add", "subtract"):
                if isinstance(left[0], Fraction) and isinstance(right[0], Fraction):
                    require(len(left) == len(right), "讲义向量算式两边的操作数维数不一致")
                    sign = 1 if operation == "add" else -1
                    return tuple(a + sign * b for a, b in zip(left, right)), True
        raise ValueError("unsupported scalar expression")

    try:
        return value(tree.body)
    except ValueError:
        return None


def _check_equality(left, relation, right, results, units):
    left = left.translate(str.maketrans("×÷−", "*/-"))
    relation = "=" if relation == "＝" else relation
    parsed = _numeric(left)
    if parsed is None:
        return False
    expected, computed = parsed
    right = right.strip()
    right = re.sub(r"(?<=\d)\s*(?:个)?百分点$", "%", right)
    marker = MARKER.fullmatch(right)
    if marker:
        name = marker[1]
        require(name in results, f"讲义引用了未定义的计算 {name}")
        low, high = results[name]
        if low != high:
            return False
        actual = low / 100 if units[name] in ("%", "个百分点") else low
        matches = expected == actual
    else:
        if not computed and "%" not in left and "%" not in right:
            return False
        actual = _numeric(right)
        if actual is None:
            return False
        matches = expected == actual[0]
        if relation == "≈" and isinstance(expected, tuple):
            return matches
        if relation == "≈" and isinstance(expected, Fraction) and re.fullmatch(PLAIN_NUMBER, right):
            places = len(right.rstrip("%").partition(".")[2])
            quantum = Fraction(1, 10 ** places * (100 if right.endswith("%") else 1))
            matches = abs(expected - actual[0]) <= quantum / 2
    require(matches, f"讲义算式与结果不一致：{left.strip()[:80]} {relation} {right[:60]}")
    return True


def _check_text(text, results, units):
    checked, pending = 0, 0
    end = 0
    previous_formula = ""
    for match in MATH_OR_CODE.finditer(text):
        between = text[end:match.start()]
        checked += sum(_check_equality(*entry.groups(), results, units)
                       for entry in PLAIN_EQUALITY.finditer(between))
        end = match.end()
        if match[2] is None:
            previous_formula = ""
            continue
        formula = re.sub(r"\\(?:dfrac|tfrac|frac)\{([0-9.-]+)\}\{([0-9.-]+)\}", r"(\1/\2)", match[2])
        formula = (formula.replace(r"\cdot", "*").replace(r"\times", "*").replace(r"\div", "/")
                   .replace(r"\%", "%").replace(r"\approx", "≈").replace("−", "-")
                   .replace("×", "*").replace("÷", "/").replace("＝", "="))
        formula = NUMERIC_MATRIX.sub(_matrix_literal, formula)
        formula = re.sub(r"(?<=\d)\s*\\text\{(?:个)?百分点\}", "%", formula)
        if POINTS.match(text, end) and re.search(r"\d\s*$", formula):
            formula = formula.rstrip() + "%"
        formula = re.sub(r"\^\{(?:\\mathsf\{T\}|\\mathrm\{T\}|T)\}|\^T", "", formula)
        formula = re.sub(r"\\(?:left|right)(?=[()\[\]])|\\[,;! ]", "", formula)
        formula = re.sub(r"(?<=[0-9.)])\s*(?=\()", "*", formula)
        parts = re.split(r"([=≈])", formula)
        if previous_formula and len(parts) == 1 and RESULT_CONNECTOR.fullmatch(between):
            relation = "≈" if "约为" in between else "="
            checked += _check_equality(previous_formula, relation, formula, results, units)
        previous_formula = parts[-1]
        for i in range(0, len(parts) - 2, 2):
            left, relation, right = parts[i:i + 3]
            if _check_equality(left, relation, right, results, units):
                checked += 1
            elif (re.match(r"\s*[-+(0-9]", left)
                  and re.search(r"[\d)]\s*[+*/^-]", left)
                  and re.search(r"\d", right)):
                pending += 1
    checked += sum(_check_equality(*entry.groups(), results, units)
                   for entry in PLAIN_EQUALITY.finditer(text[end:]))
    return checked, pending


def resolve_calculations(items, blocks):
    require(isinstance(items, list) and len(items) <= 64, "calculations 须为至多 64 项的数组")
    results, units, rendered, referenced = {}, {}, {}, set()
    definitions, active = {}, set()
    for item in items:
        require(isinstance(item, dict), "计算项须为对象")
        name = item.get("id")
        require(isinstance(name, str) and IDENTIFIER.fullmatch(name) and name not in definitions,
                "计算 ID 无效或重复")
        definitions[name] = item

    def resolve(name):
        if name in results:
            return
        require(name in definitions, f"引用了未定义的计算 {name}")
        require(name not in active, f"计算存在循环引用：{name}")
        active.add(name)
        item = definitions[name]
        operation = item.get("op")
        operands, places, unit = item.get("operands"), item.get("places"), item.get("unit")
        require(isinstance(operation, str) and operation in OPERATIONS, f"计算 {name} 的运算无效")
        lengths = range(2, 13) if operation in ("add", "multiply") else (1,) if operation == "percent" else (2,)
        require(isinstance(operands, list) and len(operands) in lengths, f"计算 {name} 的操作数数量无效")
        require(type(places) is int and 0 <= places <= 8, f"计算 {name} 的显示小数位须为 0 至 8")
        require(isinstance(unit, str) and re.fullmatch(r"[\w%°℃·/ -]{0,24}", unit), f"计算 {name} 的单位无效")
        unit = unit.strip()
        required_unit = {"percent": "%", "percent_difference": "个百分点"}.get(operation)
        if required_unit:
            require(unit == required_unit, f"计算 {name} 的输出单位须为 {required_unit}")
        else:
            require(unit not in PERCENT_UNITS, f"计算 {name} 须使用 percent 或 percent_difference 处理百分数")
        refs = [value[1:] for value in operands if isinstance(value, str) and value.startswith("@")]
        for ref in refs:
            resolve(ref)
        spans = [_operand(value, results) for value in operands]
        if operation == "percent_difference":
            require(all(units[ref] == "%" for ref in refs), f"计算 {name} 的利差输入须为百分数")
        elif operation == "percent":
            require(all(units[ref] == "" for ref in refs), f"计算 {name} 须引用无单位的小数比例")
        else:
            require(all(units[ref] not in PERCENT_UNITS for ref in refs),
                    f"计算 {name} 须先将百分数统一为小数比例")
        low, high = spans[0]
        if operation == "percent":
            low, high = low * 100, high * 100
        for span in spans[1:]:
            low, high = _combine((low, high), span, "subtract" if operation == "percent_difference" else operation)
            require(all(max(value.numerator.bit_length(), value.denominator.bit_length()) <= 512
                        for value in (low, high)), f"计算 {name} 超出数值范围")
        results[name] = low, high
        units[name] = unit
        number = _display(low, places) if low == high else f"{_display(low, places)}–{_display(high, places)}"
        rendered[name] = f"{number} {unit}" if unit else number
        active.remove(name)

    for name in definitions:
        resolve(name)

    def substitute(match):
        name = match[1]
        require(name in rendered, f"讲义引用了未定义的计算 {name}")
        referenced.add(name)
        return rendered[name]

    def substitute_math(match, text):
        if match[2] is None:
            return match[0]

        def inside_math(marker):
            rendered_value = substitute(marker)
            unit = units[marker[1]]
            tail = text[match.end():].lstrip()
            if (unit and not marker.string[marker.end():].strip("$ \t")
                    and re.match(re.escape(unit) + r"(?=$|[\s，。；、,.!?！？])", tail)):
                return rendered_value.removesuffix(f" {unit}")
            return rendered_value.replace(" %", r"\%")

        return MARKER.sub(inside_math, match[0])

    checked, pending = 0, 0
    for block in blocks:
        for field in ("title", "body"):
            if field in block:
                count, review = _check_text(block[field], results, units)
                checked += count
                pending += review
                text = block[field]
                block[field] = MARKER.sub(substitute, MATH_OR_CODE.sub(lambda match: substitute_math(match, text), text))
                require("{{calc" not in block[field], "讲义含有格式无效的计算占位符")
    # Record only the dependency closure of values actually inserted into the lecture.
    used = set()
    while referenced:
        name = referenced.pop()
        if name not in used:
            used.add(name)
            referenced.update(value[1:] for value in definitions[name]["operands"]
                              if isinstance(value, str) and value.startswith("@"))
    return checked, pending, used
