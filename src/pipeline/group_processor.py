# -*- coding: utf-8 -*-
"""凭证分组处理模块"""
from math import isfinite
from typing import Any, Dict, List, Tuple

import pandas as pd

from ..core.precision import PrecisionEngine
from ..core.algorithms import solve_subset_sum
from ..core.rules import check_rule_match

# 浮点数相等判断阈值
FLOAT_EPSILON = 1e-9


class GroupProcessor:
    """
    封装凭证分组处理逻辑，提高可读性和维护性。
    """
    def __init__(self, group_data: Tuple[Any, pd.DataFrame]):
        self.name, self.group = group_data
        self.output_rows: List[Dict[str, Any]] = []
        self.debit_items: List[Dict[str, Any]] = []
        self.credit_items: List[Dict[str, Any]] = []
        self.all_items: List[Dict[str, Any]] = []
        self.warnings: List[str] = []

    def process(self) -> Tuple[List[Dict[str, Any]], List[str]]:
        # 0. 预处理：转换数据
        self._prepare_data()

        # 1. 阶段零：结转损益特殊规则
        if self._process_profit_loss():
            return self.output_rows, self.warnings

        # 2. 阶段一：先全员精确匹配——一对一只认金额完全相等，组合搜索只找
        #    精确拆分，避免容差一对一抢在精确一对多前面把可完整拆分的凭证配残
        self._match_standard_rules(exact=True)
        self._match_algo(exact=True)

        # 3. 阶段二：精确配不平的剩余行，再用原一分容差垫底配一遍
        self._match_standard_rules(exact=False)
        self._match_algo(exact=False)

        # 4. 阶段三：兜底处理
        self._match_fallback()

        return self.output_rows, self.warnings

    def _prepare_data(self):
        # zip 保留原始行号(_orig_idx)，供主进程恢复原始行序
        for orig_idx, row in zip(self.group.index, self.group.to_dict('records')):
            row['_orig_idx'] = orig_idx
            d = row['借方发生额']
            c = row['贷方发生额']
            subject_raw = row.get('一级科目')
            # 空科目名称/汇总行不参与匹配，直接按原样保留并跳过
            subject_str = str(subject_raw).strip() if pd.notna(subject_raw) else ""
            if not subject_str or subject_str.lower() == 'nan':
                row_out = row.copy()
                row_out['对方科目'] = None
                row_out['匹配类型'] = '跳过(空科目)'
                self.output_rows.append(row_out)
                continue
            subject = subject_str
            item = {
                'row_data': row.copy(),
                'subject': subject,
                'matched': False,
                'row_id': orig_idx,
            }
            d_nonzero = abs(d) > FLOAT_EPSILON
            c_nonzero = abs(c) > FLOAT_EPSILON
            if d_nonzero and c_nonzero:
                # 借贷同行为异常数据：拆成借、贷两个独立条目分别参与匹配，
                # 避免贷方金额被静默丢弃导致合计不符
                self.warnings.append(
                    f"⚠️ 数据异常：分组{self.name} 科目「{subject}」借贷双方同时存在非零金额"
                    f"（借方={d}, 贷方={c}），已拆分为借/贷两条分别匹配。"
                )
                item_d = dict(item)
                item_d['row_data'] = row.copy()
                item_d['row_data']['贷方发生额'] = 0
                item_d['amount'] = float(PrecisionEngine.to_decimal(d))
                item_d['amount_li'] = PrecisionEngine.to_integer_li(d)
                item_d['side'] = 'debit'
                self.debit_items.append(item_d)
                item_c = dict(item)
                item_c['row_data'] = row.copy()
                item_c['row_data']['借方发生额'] = 0
                item_c['amount'] = float(PrecisionEngine.to_decimal(c))
                item_c['amount_li'] = PrecisionEngine.to_integer_li(c)
                item_c['side'] = 'credit'
                self.credit_items.append(item_c)
                continue

            if d > 0:
                item['amount'] = float(PrecisionEngine.to_decimal(d))
                item['amount_li'] = PrecisionEngine.to_integer_li(d)
                item['side'] = 'debit'
                self.debit_items.append(item)
            elif c < 0:
                item['amount'] = float(PrecisionEngine.to_decimal(abs(c)))
                item['amount_li'] = PrecisionEngine.to_integer_li(abs(c))
                item['side'] = 'debit'
                self.debit_items.append(item)
            elif c > 0:
                item['amount'] = float(PrecisionEngine.to_decimal(c))
                item['amount_li'] = PrecisionEngine.to_integer_li(c)
                item['side'] = 'credit'
                self.credit_items.append(item)
            elif d < 0:
                item['amount'] = float(PrecisionEngine.to_decimal(abs(d)))
                item['amount_li'] = PrecisionEngine.to_integer_li(abs(d))
                item['side'] = 'credit'
                self.credit_items.append(item)
            else:
                item['amount'] = 0
                item['amount_li'] = 0
                item['side'] = 'skip'
                row_out = row.copy()
                row_out['对方科目'] = None
                row_out['匹配类型'] = '无发生额'
                self.output_rows.append(row_out)

        self.debit_items.sort(key=lambda x: x['amount_li'], reverse=True)
        self.credit_items.sort(key=lambda x: x['amount_li'], reverse=True)
        self.all_items = self.debit_items + self.credit_items

    def _add_match(self, item1: Dict, item2_list: List[Dict], match_type: str = "算法生成"):
        if len(item2_list) == 1:
            # 一对一两行金额差在容差内也算配对成功，但两行都保留原金额，
            # 不按对侧改写，保证输出金额与原账一致
            match_item = item2_list[0]
            row_out = item1['row_data'].copy()
            row_out['对方科目'] = match_item['subject']
            row_out['匹配类型'] = match_type
            self.output_rows.append(row_out)

            row_out_2 = match_item['row_data'].copy()
            row_out_2['对方科目'] = item1['subject']
            row_out_2['匹配类型'] = match_type
            self.output_rows.append(row_out_2)
            return

        split_total = 0.0
        for match_item in item2_list:
            row_out = item1['row_data'].copy()
            row_out['对方科目'] = match_item['subject']
            row_out['匹配类型'] = match_type
            amt = match_item['amount']
            if item1['side'] == 'debit':
                if row_out['借方发生额'] > 0: row_out['借方发生额'] = amt
                else: row_out['贷方发生额'] = -amt
            else:
                if row_out['贷方发生额'] > 0: row_out['贷方发生额'] = amt
                else: row_out['借方发生额'] = -amt
            split_total += amt
            self.output_rows.append(row_out)

            row_out_2 = match_item['row_data'].copy()
            row_out_2['对方科目'] = item1['subject']
            row_out_2['匹配类型'] = match_type
            self.output_rows.append(row_out_2)

        # 一对多/多对一凑数与原行金额的容差零头单独成行，不再丢掉
        self._append_tail_row(item1, item1['amount'] - split_total)

    def _append_tail_row(self, item: Dict, diff: float):
        """容差配对后主行的零头单独成行保留，保证输出合计与原账一致。"""
        diff = round(diff, 4)
        if abs(diff) <= FLOAT_EPSILON:
            return
        row = item['row_data'].copy()
        if item['side'] == 'debit':
            if row['借方发生额'] > 0: row['借方发生额'] = diff
            else: row['贷方发生额'] = -diff
        else:
            if row['贷方发生额'] > 0: row['贷方发生额'] = diff
            else: row['借方发生额'] = -diff
        row['对方科目'] = '未找到匹配'
        row['匹配类型'] = '容差调整'
        self.output_rows.append(row)

    def _is_profit_subject(self, subj: str) -> bool:
        s = str(subj).strip()
        if any(x in s for x in ["费用", "成本", "折旧", "减值", "摊销"]):
            return False
        # 兼容"4103\本年利润"这类"编码\名称"格式，改用包含匹配而非开头匹配
        return ("本年利润" in s) or ("利润分配" in s)

    def _process_profit_loss(self) -> bool:
        profit_items = [x for x in self.all_items if self._is_profit_subject(x['subject'])]
        if not profit_items:
            return False
        if len(profit_items) > 1:
            # 多条损益科目时，特殊规则会错误吞并到第一条；回退到通用匹配更安全。
            return False

        other_items = [x for x in self.all_items if x not in profit_items]
        if not other_items:
            return False

        for item in self.all_items: item['matched'] = True

        p_debit_sum = sum(p['amount'] for p in profit_items if p['side'] == 'debit')
        p_credit_sum = sum(p['amount'] for p in profit_items if p['side'] == 'credit')
        p_net = p_debit_sum - p_credit_sum

        target_col = '借方发生额' if p_net >= -FLOAT_EPSILON else '贷方发生额'
        calc_p_net = 0

        for o_item in other_items:
            row_o = o_item['row_data'].copy()
            row_o['对方科目'] = profit_items[0]['subject']
            row_o['匹配类型'] = '结转损益规则'
            self.output_rows.append(row_o)

            row_p = profit_items[0]['row_data'].copy()
            row_p['对方科目'] = o_item['subject']
            row_p['匹配类型'] = '结转损益规则(拆分)'
            row_p['借方发生额'] = 0
            row_p['贷方发生额'] = 0

            val = o_item['amount']
            is_o_debit = (o_item['side'] == 'debit')
            should_be_debit = not is_o_debit

            if should_be_debit: calc_p_net += val
            else: calc_p_net -= val

            is_target_debit = (target_col == '借方发生额')
            final_val = 0
            if is_target_debit:
                final_val = val if should_be_debit else -val
            else:
                final_val = -val if should_be_debit else val
            row_p[target_col] = final_val
            self.output_rows.append(row_p)

        diff = p_net - calc_p_net
        if not PrecisionEngine.amounts_match(diff, 0, tolerance_li=100):
            row_diff = profit_items[0]['row_data'].copy()
            row_diff['对方科目'] = '损益结转误差调整'
            row_diff['匹配类型'] = '结转损益规则(调整)'
            row_diff['借方发生额'] = 0
            row_diff['贷方发生额'] = 0
            diff_clean = float(PrecisionEngine.to_decimal(diff))
            if target_col == '借方发生额': row_diff['借方发生额'] = diff_clean
            else: row_diff['贷方发生额'] = -diff_clean
            self.output_rows.append(row_diff)
        return True

    def _match_standard_rules(self, exact=False):
        # exact=True 时只认金额完全相等、组合精确凑平；False 时用原一分容差垫底
        tolerance_li = 0 if exact else None
        subset_tolerance = 0.0 if exact else 0.01
        # 1.1 一对一
        for d in self.debit_items:
            if d['matched']: continue
            for c in self.credit_items:
                if c['matched'] or c['row_id'] == d['row_id']: continue
                if PrecisionEngine.amounts_match(d['amount'], c['amount'], tolerance_li) and check_rule_match(d['subject'], c['subject']):
                    d['matched'] = True
                    c['matched'] = True
                    self._add_match(d, [c], match_type="标准模板")
                    break
        # 1.2 一对多
        for d in self.debit_items:
            if d['matched']: continue
            candidates = [(i, c) for i, c in enumerate(self.credit_items)
                          if not c['matched'] and c['row_id'] != d['row_id']
                          and PrecisionEngine.compare_amounts(c['amount'], d['amount']) <= 0
                          and check_rule_match(d['subject'], c['subject'])]
            match = solve_subset_sum(d['amount'], candidates, tolerance=subset_tolerance)
            if match:
                d['matched'] = True
                matched_credits = []
                for idx, c in match:
                    c['matched'] = True
                    matched_credits.append(c)
                self._add_match(d, matched_credits, match_type="标准模板")
        # 1.3 多对一
        for c in self.credit_items:
            if c['matched']: continue
            candidates = [(i, d) for i, d in enumerate(self.debit_items)
                          if not d['matched'] and d['row_id'] != c['row_id']
                          and PrecisionEngine.compare_amounts(d['amount'], c['amount']) <= 0
                          and check_rule_match(d['subject'], c['subject'])]
            match = solve_subset_sum(c['amount'], candidates, tolerance=subset_tolerance)
            if match:
                c['matched'] = True
                matched_debits = []
                for idx, d in match:
                    d['matched'] = True
                    matched_debits.append(d)
                self._add_match(c, matched_debits, match_type="标准模板")

    def _match_algo(self, exact=False):
        tolerance_li = 0 if exact else None
        subset_tolerance = 0.0 if exact else 0.01
        # 2.1 一对一
        for d in self.debit_items:
            if d['matched']: continue
            for c in self.credit_items:
                if c['matched'] or c['row_id'] == d['row_id']: continue
                if PrecisionEngine.amounts_match(d['amount'], c['amount'], tolerance_li):
                    d['matched'] = True
                    c['matched'] = True
                    self._add_match(d, [c], match_type="算法生成")
                    break
        # 2.2 一对多
        for d in self.debit_items:
            if d['matched']: continue
            candidates = [(i, c) for i, c in enumerate(self.credit_items)
                          if not c['matched'] and c['row_id'] != d['row_id']
                          and PrecisionEngine.compare_amounts(c['amount'], d['amount']) <= 0]
            match = solve_subset_sum(d['amount'], candidates, tolerance=subset_tolerance)
            if match:
                d['matched'] = True
                matched_credits = []
                for idx, c in match:
                    c['matched'] = True
                    matched_credits.append(c)
                self._add_match(d, matched_credits, match_type="算法生成")
        # 2.3 多对一
        for c in self.credit_items:
            if c['matched']: continue
            candidates = [(i, d) for i, d in enumerate(self.debit_items)
                          if not d['matched'] and d['row_id'] != c['row_id']
                          and PrecisionEngine.compare_amounts(d['amount'], c['amount']) <= 0]
            match = solve_subset_sum(c['amount'], candidates, tolerance=subset_tolerance)
            if match:
                c['matched'] = True
                matched_debits = []
                for idx, d in match:
                    d['matched'] = True
                    matched_debits.append(d)
                self._add_match(c, matched_debits, match_type="算法生成")

    def _match_fallback(self):
        unmatched_debit = [d for d in self.debit_items if not d['matched']]
        unmatched_credit = [c for c in self.credit_items if not c['matched']]
        d_idx = 0
        c_idx = 0

        def _set_split_amount(row_data, val):
            """根据原始行数据中的非零列设置拆分后的金额（保留红字符号）。"""
            d_orig = row_data.get('借方发生额', 0)
            c_orig = row_data.get('贷方发生额', 0)
            if abs(d_orig) > FLOAT_EPSILON:
                sign = 1 if d_orig > 0 else -1
                row_data['借方发生额'] = val * sign
            elif abs(c_orig) > FLOAT_EPSILON:
                sign = 1 if c_orig > 0 else -1
                row_data['贷方发生额'] = val * sign

        while d_idx < len(unmatched_debit) and c_idx < len(unmatched_credit):
            d_item = unmatched_debit[d_idx]
            c_item = unmatched_credit[c_idx]
            if d_item['row_id'] == c_item['row_id']:
                # 同行拆出的借/贷条目不允许互相配对：从后面换一个不同行的贷方上来；
                # 换不到就结束循环，双方都会落入下方"异常剩余"，金额不丢
                swap_j = next((j for j in range(c_idx + 1, len(unmatched_credit))
                               if unmatched_credit[j]['row_id'] != d_item['row_id']), None)
                if swap_j is None:
                    break
                unmatched_credit[c_idx], unmatched_credit[swap_j] = \
                    unmatched_credit[swap_j], unmatched_credit[c_idx]
                c_item = unmatched_credit[c_idx]
            if 'rem_amount' not in d_item: d_item['rem_amount'] = d_item['amount']
            if 'rem_amount' not in c_item: c_item['rem_amount'] = c_item['amount']
            val_d = d_item['rem_amount']
            val_c = c_item['rem_amount']
            matched_val = min(val_d, val_c)

            row_d = d_item['row_data'].copy()
            row_d['对方科目'] = c_item['subject']
            row_d['匹配类型'] = '算法生成(兜底拆分)'
            _set_split_amount(row_d, matched_val)
            self.output_rows.append(row_d)

            row_c = c_item['row_data'].copy()
            row_c['对方科目'] = d_item['subject']
            row_c['匹配类型'] = '算法生成(兜底拆分)'
            _set_split_amount(row_c, matched_val)
            self.output_rows.append(row_c)

            if PrecisionEngine.amounts_match(val_d, matched_val):
                d_idx += 1
                # 容差内的剩余零头单独成行保留，不静默丢弃
                self._append_tail_row(d_item, val_d - matched_val)
            else:
                d_item['rem_amount'] -= matched_val
            if PrecisionEngine.amounts_match(val_c, matched_val):
                c_idx += 1
                self._append_tail_row(c_item, val_c - matched_val)
            else:
                c_item['rem_amount'] -= matched_val

        for i in range(d_idx, len(unmatched_debit)):
            d = unmatched_debit[i]
            row = d['row_data'].copy()
            row['对方科目'] = '未找到匹配'
            row['匹配类型'] = '算法生成(异常剩余)'
            rem = d.get('rem_amount', d['amount'])
            d_orig = row.get('借方发生额', 0)
            c_orig = row.get('贷方发生额', 0)
            if abs(d_orig) > FLOAT_EPSILON:
                sign = 1 if d_orig > 0 else -1
                row['借方发生额'] = rem * sign
            elif abs(c_orig) > FLOAT_EPSILON:
                sign = 1 if c_orig > 0 else -1
                row['贷方发生额'] = rem * sign
            self.output_rows.append(row)

        for i in range(c_idx, len(unmatched_credit)):
            c = unmatched_credit[i]
            row = c['row_data'].copy()
            row['对方科目'] = '未找到匹配'
            row['匹配类型'] = '算法生成(异常剩余)'
            rem = c.get('rem_amount', c['amount'])
            d_orig = row.get('借方发生额', 0)
            c_orig = row.get('贷方发生额', 0)
            if abs(d_orig) > FLOAT_EPSILON:
                sign = 1 if d_orig > 0 else -1
                row['借方发生额'] = rem * sign
            elif abs(c_orig) > FLOAT_EPSILON:
                sign = 1 if c_orig > 0 else -1
                row['贷方发生额'] = rem * sign
            self.output_rows.append(row)


def _split_contiguous_balanced_groups(processor: GroupProcessor,
                                      group: pd.DataFrame, check_time=None) -> List[pd.DataFrame] | None:
    """仅在完整原始行构成多个连续、严格平衡的分录组时拆组。"""
    if len(group) < 4 or not group.index.is_unique or not group.index.is_monotonic_increasing:
        return None

    groups = []
    start = 0
    balance_li = 0
    profit_count = 0
    for position, (_, row) in enumerate(group.iterrows()):
        if check_time:
            check_time()
        subject = row['一级科目']
        if pd.isna(subject) or not str(subject).strip() or str(subject).strip().lower() == 'nan':
            return None
        if processor._is_profit_subject(str(subject)):
            profit_count += 1
            if profit_count > 1:
                return None

        debit, credit = float(row['借方发生额']), float(row['贷方发生额'])
        if not isfinite(debit) or not isfinite(credit):
            return None
        # 红字仍保留原符号；同侧正负抵销也可构成完整平衡分录。
        if (debit != 0) == (credit != 0):
            return None
        debit_li = PrecisionEngine.to_integer_li(debit)
        credit_li = PrecisionEngine.to_integer_li(credit)
        if debit_li == credit_li:
            return None
        balance_li += debit_li - credit_li
        if balance_li == 0:
            groups.append(group.iloc[start:position + 1])
            start = position + 1

    # ponytail: 行序与平衡只支持连续分录；交错分录需另有业务证据才扩展。
    return groups if start == len(group) and len(groups) > 1 else None


def process_group(group_data: Tuple[Any, pd.DataFrame]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """结转损益优先，其余凭证先拆分再复用原匹配流程。"""
    processor = GroupProcessor(group_data)
    if any(processor._is_profit_subject(subject)
           for subject in group_data[1]["一级科目"].dropna()):
        return processor.process()
    from .分录判断 import choose_voucher_groups, monotonic, SPLIT_TIME_LIMIT_SECONDS
    deadline = monotonic() + SPLIT_TIME_LIMIT_SECONDS
    def check_time():
        if monotonic() >= deadline:
            raise TimeoutError(f"拆分未完成：达到每张凭证{SPLIT_TIME_LIMIT_SECONDS}秒上限")
    split_warnings = []
    try:
        groups = _split_contiguous_balanced_groups(processor, group_data[1], check_time)
    except Exception as exc:
        rows, warnings = processor.process()
        return rows, warnings + [f"分组{group_data[0]}分录识别失败，已按原凭证处理：{exc}"]
    try:
        from ..utils.logger import logger
        decision = choose_voucher_groups(group_data[1], groups, deadline=deadline)
        if not decision.complete:
            split_warnings.append(f"凭证{group_data[0]}：{decision.reason}")
        groups = ([group_data[1].iloc[list(part)] for part in decision.groups]
                  if decision.groups else None)
        logger.debug("凭证%s 分录判断：%s；候选=%s；三维分数=%s；比较票数=%s",
                     group_data[0], decision.reason, decision.candidates, decision.scores,
                     decision.votes)
        if len(group_data[1]) >= 4:
            logger.info("凭证%s 分录判断：%s；采用原始行组=%s",
                        group_data[0], decision.reason,
                        tuple(tuple(group_data[1].index[i] for i in part)
                              for part in decision.groups) if decision.groups else None)
    except Exception as exc:
        # 新判断失败只退回此前已验证的连续分法，不抹掉红字分录边界。
        from ..utils.logger import logger
        logger.warning("凭证%s 三维判断失败，保留原连续处理：%s", group_data[0], exc)
    if groups is None:
        rows, warnings = processor.process()
        return rows, warnings + split_warnings

    rows, warnings = [], split_warnings
    for group in groups:
        group_rows, group_warnings = GroupProcessor((group_data[0], group)).process()
        rows.extend(group_rows)
        warnings.extend(group_warnings)
    return rows, warnings
