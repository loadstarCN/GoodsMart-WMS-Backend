from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from sqlalchemy import and_, func, case, extract
from sqlalchemy.orm import joinedload, selectinload
from extensions.db import *
from warehouse.common.search import number_conditions
from extensions.error import BadRequestException, ConflictException, NotFoundException
from extensions.transaction import transactional
from warehouse.common import require_non_negative_int, require_fields, delete_batch_with_details
from warehouse.common.locks import lock_row
from warehouse.common.batch_idempotency import parse_client_batch_id, find_batch, replay_or_conflict, insert_batch
from warehouse.common.validation import require_active_task
from warehouse.common import clock
from warehouse.asn.models import ASN, ASNDetail
from warehouse.asn.services import ASNService
from warehouse.asn.spec_capture import assert_capturable_on_complete, pending_condition
from warehouse.stock.lots import assert_receivable
from .models import SortingTask, SortingTaskDetail, SortingTaskStatusLog, SortingBatch, SortingQuantityCorrection

class SortingTaskService:

    # 分拣累计量（合格 + 损坏）允许超出 ASN 计划量的容差（件）。默认 0：不允许多分拣。
    OVERAGE_TOLERANCE = 0

    # ------------------------------------------------------------------------------------
    # SortingTaskService 私有方法
    # ------------------------------------------------------------------------------------

    @staticmethod
    def _get_instance(task_or_id: int | SortingTask) -> SortingTask:
        """
        根据传入参数返回 SortingTask 实例。
        如果参数为 int，则调用 get_task 获取 SortingTask 实例；
        否则直接返回传入的 SortingTask 实例。
        """
        if isinstance(task_or_id, int):
            return SortingTaskService.get_task(task_or_id)
        return task_or_id

    @staticmethod
    def _lock(task_or_id: int | SortingTask) -> SortingTask:
        """
        状态转换 / 批次与明细增删改前调用：先锁 ASN 行、再锁任务行（全系统统一的加锁顺序），
        拿到锁后重读状态。并发的重复提交在调用方现有的状态检查处挡下；
        计划量按整张 ASN 校验，锁 ASN 也让同一 ASN 下不同任务的追加串行。
        """
        task = SortingTaskService._get_instance(task_or_id)
        lock_row(task.asn)
        # 所属 ASN 已取消（任务被停用）→ 409 16088
        return require_active_task(lock_row(task), 'Sorting Task')

    @staticmethod
    def _parse_datetime(value, where=None):
        """operation_time：None / datetime / ISO 8601 字符串 → 带时区的 UTC（不带偏移的按 where —— 任务所属仓库 ——
        的时区，warehouse/common/clock.parse_input_datetime）"""
        if value is None or isinstance(value, (str, datetime)):
            try:
                return clock.parse_input_datetime(value, where)
            except ValueError:
                pass
        raise BadRequestException("operation_time must be an ISO8601 datetime", 14021)

    @staticmethod
    def _detail_quantities(item: dict) -> tuple:
        """从明细项里取出并校验 (goods_id, sorted_quantity, damage_quantity)"""
        require_fields(item, 'goods_id')
        goods_id = item['goods_id']
        sorted_quantity = require_non_negative_int(item.get('sorted_quantity'), 'sorted_quantity')
        damage_quantity = require_non_negative_int(item.get('damage_quantity'), 'damage_quantity')
        rejected_quantity = require_non_negative_int(item.get('rejected_quantity', 0), 'rejected_quantity')
        reasons = []
        for field in ('rejection_reason','concession_reason'):
            value = item.get(field) or ''
            if not isinstance(value, str) or len(value.strip()) > 500:
                raise BadRequestException('Reason must be text of at most 500 characters', field=field)
            reasons.append(value.strip())
        if rejected_quantity and not reasons[0]:
            raise BadRequestException('Rejection reason is required', field='rejection_reason')
        from warehouse.stock.lots import lot_for_goods
        lot = lot_for_goods(goods_id, item.get('lot_id'))
        return goods_id, sorted_quantity, damage_quantity, lot.id if lot else 0, rejected_quantity, *reasons

    @staticmethod
    def _assert_batch_in_task(task: SortingTask, batch_id) -> SortingBatch:
        """明细挂靠的批次必须属于同一个任务"""
        require_fields({'batch_id': batch_id}, 'batch_id')
        batch = db.session.get(SortingBatch, batch_id)
        if not batch or batch.sorting_task_id != task.id:
            raise BadRequestException(f"Batch (id={batch_id}) does not belong to Sorting Task (id={task.id})", 16058)
        return batch

    @staticmethod
    def _assert_within_planned(task: SortingTask, incoming_by_goods: dict | None = None,
                               exclude_detail_id: int | None = None, *, reviewing_overage=False):
        """
        按商品维度校验分拣累计量（合格 + 损坏）不超过 ASN 计划量。

        累计量 = 该 ASN 所有启用分拣任务的现有明细量 + incoming_by_goods 本次拟新增量
        （exclude_detail_id 用于更新明细时把自身旧值排除）。

        create_batch 是纯追加操作，前端断网重试、连点都会重复 append，撑大
        sorted_quantity 并在 asn_completed 处虚增 sorted_stock。此校验作为服务端
        权威防线，同时拒绝 ASN 明细里没有的商品。
        """
        incoming_by_goods = incoming_by_goods or {}
        asn = task.asn

        planned = {}
        for d in asn.details:
            planned[d.goods_id] = planned.get(d.goods_id, 0) + (d.quantity or 0)

        query = (
            db.session.query(
                SortingTaskDetail.goods_id,
                func.sum(SortingTaskDetail.sorted_quantity + SortingTaskDetail.damage_quantity),
                func.sum(SortingTaskDetail.rejected_quantity),
            )
            .join(SortingTask, SortingTaskDetail.sorting_task_id == SortingTask.id)
            .filter(SortingTask.asn_id == asn.id, SortingTask.is_active == True)
        )
        if exclude_detail_id is not None:
            query = query.filter(SortingTaskDetail.id != exclude_detail_id)
        existing = {gid: (received or 0, rejected or 0)
                    for gid, received, rejected in query.group_by(SortingTaskDetail.goods_id).all()}

        for gid in set(existing) | set(incoming_by_goods):
            if gid not in planned:
                raise BadRequestException(f"Goods {gid} is not part of ASN {asn.id}", 16057)
            received, rejected = existing.get(gid, (0, 0))
            total = received + rejected + incoming_by_goods.get(gid, 0)
            if not reviewing_overage and total > planned[gid] + SortingTaskService.OVERAGE_TOLERANCE:
                raise BadRequestException(
                    f"Sorted quantity exceeds planned quantity for goods {gid}: "
                    f"total {total} > planned {planned[gid]}.",
                    16062
                )
        variances = []
        for gid, quantity in sorted(planned.items()):
            received, rejected = existing.get(gid, (0, 0))
            if received + rejected != quantity:
                variances.append(dict(goods_id=gid, planned=quantity, received=received, rejected=rejected))
        return variances

    # 状态更新 & 状态日志
    @staticmethod
    @transactional
    def _update_task_status(task: SortingTask, new_status: str, operator_id: int) -> SortingTask:
        """
        更新 SortingTask 的状态，并写入状态变更日志（SortingTaskStatusLog）。
        如有需要，设置 started_at 或 completed_at。
        """
        if new_status not in SortingTask.SORTING_TASK_STATUSES:
            raise BadRequestException(f"Invalid status value: {new_status}", 14007)

        old_status = task.status

        # 状态切换逻辑
        task.status = new_status
        now = clock.now()
        if old_status == 'pending' and new_status == 'in_progress':
            task.started_at = now
        elif old_status == 'in_progress' and new_status == 'completed':
            task.completed_at = now

        # 写入状态变更日志
        status_log = SortingTaskStatusLog(
            task_id=task.id,
            old_status=old_status,
            new_status=new_status,
            operator_id=operator_id,
            changed_at=now
        )
        db.session.add(status_log)
        db.session.flush()

        # db.session.commit()
        return task

    # ------------------------------------------------------------------------------------
    # SortingTaskService 公共方法
    # ------------------------------------------------------------------------------------


    @staticmethod
    def list_tasks(filters: dict):
        """
        根据过滤条件，返回 SortingTask 的查询对象。
        """
        # 列表 schema 逐行汇总 task_details 与 asn.details，预加载避免 N+1
        query = (
            SortingTask.query
            .options(
                selectinload(SortingTask.task_details),
                selectinload(SortingTask.quantity_corrections),
                joinedload(SortingTask.asn).selectinload(ASN.details),
            )
            .order_by(SortingTask.id.desc())
        )

        if filters.get('asn_id'):
            query = query.filter(SortingTask.asn_id == filters['asn_id'])
        if filters.get('status'):
            query = query.filter(SortingTask.status == filters['status'])

        # 如果 filters 中没有 is_active 或其值为 None，则只返回 is_active=True
        if 'is_active' not in filters or filters['is_active'] is None:
            query = query.filter(SortingTask.is_active == True)
        else:
            # 否则按用户传入的值进行过滤
            query = query.filter(SortingTask.is_active == filters['is_active'])

        # 搜索ASN.id 或 ASN.tracking_number，或者在detail中的goods.code
        if filters.get('keyword'):
            keyword = filters['keyword']
            # 单号：纯数字（任务或入库单编号）、SORT-3（任务）、ASN-12（入库单）
            conditions = number_conditions(keyword, {'SORT': [SortingTask.id], 'ASN': [SortingTask.asn_id]},
                                           [SortingTask.id, SortingTask.asn_id])

            conditions.append(SortingTask.asn.has(ASN.details.any(ASNDetail.goods.has(code=keyword))))
            query = query.filter(db.or_(*conditions))

        query = query.join(ASN, SortingTask.asn_id == ASN.id)
        start, end = filters.get('received_from'), filters.get('received_to')
        if start and end and start > end:
            raise BadRequestException('received_from must not be after received_to', 10022)
        query = clock.filter_time_range(query, ASN.received_at, start, end, filters.get('warehouse_id'))
        conditions = {
            'has_pending_correction': SortingTask.quantity_corrections.any(SortingQuantityCorrection.status == 'pending'),
            'has_damage': db.or_(
                and_(SortingTask.status != 'completed', SortingTask.task_details.any(SortingTaskDetail.damage_quantity > 0)),
                and_(SortingTask.status == 'completed', ASN.details.any(ASNDetail.damage_quantity > 0)),
            ),
            'has_variance': SortingTask.has_variance,
            'spec_pending': pending_condition(),
        }
        for key, condition in conditions.items():
            if filters.get(key) is not None:
                query = query.filter(condition if filters[key] else ~condition)


        if filters.get('warehouse_id'):
            query = query.filter(ASN.warehouse_id == filters['warehouse_id'])
        if filters.get('warehouse_ids'):
            query = query.filter(ASN.warehouse_id.in_(filters['warehouse_ids']))

        return query

    @staticmethod
    def get_task(task_id: int) -> SortingTask:
        """
        根据 task_id 获取单个 SortingTask，不存在时抛出 404
        """
        return get_object_or_404(SortingTask, task_id)

    # 没有 create_task：分拣任务只由 ASN 收货时自动生成（create_sorting_task_from_asn），手工新建接口已去掉


    @staticmethod
    @transactional
    def update_task(task_or_id: int | SortingTask, data: dict) -> SortingTask:
        """
        更新指定 SortingTask（仅当其 status 为 pending 时）。
        asn_id 不能改（409 16116）：把任务挪到另一张 ASN 等于手工给它加一个分拣任务（B-81 已去掉手工新建），
        会造成一张 ASN 两个分拣任务；原样提交照常。status / is_active 只能经 process / complete 或 ASN cancel 变更。
        """
        task = SortingTaskService._lock(task_or_id)
        if task.status != 'pending':
            raise BadRequestException("Cannot update a non-pending Sorting Task", 16001)

        if data.get('asn_id') is not None and data['asn_id'] != task.asn_id:
            raise ConflictException(
                f"The ASN of Sorting Task {task.id} cannot be changed (it belongs to ASN {task.asn_id}).", 16116,
                details={'asn_id': task.asn_id},
            )

        db.session.add(task)
        db.session.flush()
        # db.session.commit()
        return task

    @staticmethod
    @transactional
    def delete_task(task_or_id: int | SortingTask):
        """
        删除指定 SortingTask。规则：
        - 只能删 pending 的任务（400 16002）
        - 所属 ASN 处于 received、且这是它唯一启用中的分拣任务时不能删（409 16087）：received 的 ASN
          只能经分拣完成推进到 completed，删掉最后一个任务后 ASN 永远停在 received。
          同一 ASN 还有其他启用中的分拣任务（例如手工多建的重复任务）时可以删
          ASN 为 pending（收货前手工建的任务）/ completed / closed 时 pending 任务仍可删
        """
        # 先锁 ASN、再锁任务并重读：与并发的收货 / 取消 / 分拣开始串行
        task = SortingTaskService._lock(task_or_id)
        if task.status != 'pending':
            raise BadRequestException("Cannot delete a non-pending Sorting Task", 16002)
        if task.asn is not None and task.asn.status == 'received' and not SortingTask.query.filter(
                SortingTask.asn_id == task.asn_id, SortingTask.id != task.id,
                SortingTask.is_active.is_(True)).first():
            raise ConflictException(
                f"Cannot delete a Sorting Task of a received ASN (id={task.asn_id}); "
                f"the ASN can only be completed through sorting.",
                16087, details={'asn_id': task.asn_id}
            )

        db.session.delete(task)
        # db.session.commit()

    # ------------------------------------------------------------------------------------
    # TaskDetail 相关
    # ------------------------------------------------------------------------------------
    @staticmethod
    def list_task_details(task_or_id: int | SortingTask):
        """
        获取指定 SortingTask 下所有的 SortingTaskDetail
        """
        task = SortingTaskService._get_instance(task_or_id)
        return task.task_details

    @staticmethod
    def get_task_detail(task_id: int, detail_id: int) -> SortingTaskDetail:
        """
        根据 detail_id 获取单个 SortingTaskDetail，并校验其 sorting_task_id 是否匹配
        """
        detail = get_object_or_404(SortingTaskDetail, detail_id)
        if detail.sorting_task_id != task_id:
            raise NotFoundException(f"Sorting Task Detail (id={detail_id}) not found in Sorting Task (id={task_id}).", 13001)
        return detail

    @staticmethod
    @transactional
    def create_task_detail(task_id: int | SortingTask, data: dict, created_by_id: int) -> SortingTaskDetail:
        """
        创建新的 SortingTaskDetail（仅当所属的 SortingTask 为 in_progress）。

        注意：此时需要在 data 中包含 batch_id 才能正确关联到 SortingBatch，
        且 goods 必须在 ASN 明细内、累计量不得超过计划量。
        """
        task = SortingTaskService._lock(task_id)
        if task.status != 'in_progress':
            raise BadRequestException("Cannot create Sorting Task Detail in a non-in-progress Sorting Task", 16009)

        batch = SortingTaskService._assert_batch_in_task(task, data.get('batch_id'))
        goods_id, sorted_quantity, damage_quantity, lot_id, rejected_quantity, rejection_reason, concession_reason = SortingTaskService._detail_quantities(data)
        if sorted_quantity+damage_quantity > 0:
            assert_receivable(goods_id, lot_id or None, task.asn.warehouse_id, concession_reason)
        SortingTaskService._assert_within_planned(task, {goods_id: sorted_quantity + damage_quantity + rejected_quantity})

        new_detail = SortingTaskDetail(
            sorting_task_id=task.id,
            batch_id=batch.id,               # 必填字段，关联分拣批次
            goods_id=goods_id,
            lot_id=lot_id or None,
            sorted_quantity=sorted_quantity,
            damage_quantity=damage_quantity,
            rejected_quantity=rejected_quantity, rejection_reason=rejection_reason or None, concession_reason=concession_reason or None,
            operator_id=created_by_id
        )
        db.session.add(new_detail)
        db.session.flush()
        # db.session.commit()
        return new_detail


    @staticmethod
    @transactional
    def update_task_detail(task_or_id: int | SortingTask, detail_id: int, data: dict) -> SortingTaskDetail:
        """
        更新指定 SortingTaskDetail（仅当所属的 SortingTask 为 in_progress）。
        """
        task = SortingTaskService._lock(task_or_id)
        if task.status != 'in_progress':
            raise BadRequestException("Cannot update Sorting Task Detail in a non-in-progress Sorting Task", 16010)

        detail = SortingTaskService.get_task_detail(task.id, detail_id)

        if 'expected_quantities' in data:
            expected = data['expected_quantities']
            fields = ('sorted_quantity', 'damage_quantity', 'rejected_quantity')
            if (not isinstance(expected, dict) or set(expected) != set(fields)
                    or any(type(value) is not int or value < 0 for value in expected.values())):
                raise BadRequestException('Expected all three original quantities', field='expected_quantities')
            # The detail may already be in the session from before the task lock.
            db.session.refresh(detail)
            current = {key: getattr(detail, key) or 0 for key in fields}
            if expected != current or ('expected_rejection_reason' in data
                    and data['expected_rejection_reason'] != (detail.rejection_reason or '')):
                raise ConflictException('The sorting record changed. Reload the sorting task', 17035)

        # 如果要更新 batch_id，必须仍是本任务的批次
        if 'batch_id' in data:
            detail.batch_id = SortingTaskService._assert_batch_in_task(task, data['batch_id']).id

        merged = {
            'goods_id': data.get('goods_id', detail.goods_id),
            'lot_id': data.get('lot_id', detail.lot_id),
            'sorted_quantity': data.get('sorted_quantity', detail.sorted_quantity),
            'damage_quantity': data.get('damage_quantity', detail.damage_quantity),
            'rejected_quantity': data.get('rejected_quantity', detail.rejected_quantity),
            'rejection_reason': data.get('rejection_reason', detail.rejection_reason),
            'concession_reason': data.get('concession_reason', detail.concession_reason),
        }
        goods_id, sorted_quantity, damage_quantity, lot_id, rejected_quantity, rejection_reason, concession_reason = SortingTaskService._detail_quantities(merged)
        if sorted_quantity+damage_quantity > 0:
            assert_receivable(goods_id, lot_id or None, task.asn.warehouse_id, concession_reason)
        SortingTaskService._assert_within_planned(
            task, {goods_id: sorted_quantity + damage_quantity + rejected_quantity}, exclude_detail_id=detail.id
        )

        detail.goods_id = goods_id
        detail.lot_id = lot_id or None
        detail.sorted_quantity = sorted_quantity
        detail.damage_quantity = damage_quantity
        detail.rejected_quantity = rejected_quantity
        detail.rejection_reason, detail.concession_reason = rejection_reason or None, concession_reason or None
        db.session.add(detail)
        db.session.flush()

        # db.session.commit()
        return detail

    @staticmethod
    @transactional
    def delete_task_detail(task_or_id: int | SortingTask, detail_id: int):
        """
        删除指定的 SortingTaskDetail（仅当所属的 SortingTask 状态为 in_progress）。
        """
        task = SortingTaskService._lock(task_or_id)
        if task.status != 'in_progress':
            raise BadRequestException("Cannot delete Sorting Task Detail in a non-in-progress Sorting Task",16011)

        detail = SortingTaskService.get_task_detail(task.id, detail_id)
        db.session.delete(detail)
        # db.session.commit()

    # -------------------------------------------------------------------------
    # Sorting Batch 相关 (增删改查)
    # -------------------------------------------------------------------------
    @staticmethod
    def list_batches(task_or_id: int | SortingTask):
        """
        获取指定 SortingTask 下所有的 SortingBatch
        """
        task = SortingTaskService._get_instance(task_or_id)
        return task.batches  # 返回列表

    @staticmethod
    def get_batch(task_id: int, batch_id: int) -> SortingBatch:
        """
        根据 batch_id 获取单个 SortingBatch，并验证其 sorting_task_id 是否匹配
        """
        batch = get_object_or_404(SortingBatch, batch_id)
        if batch.sorting_task_id != task_id:
            raise NotFoundException(f"Batch (id={batch_id}) not found in Task (id={task_id}).", 13001)
        return batch

    @staticmethod
    def _batch_rows(batch: SortingBatch) -> list:
        """批次明细的比较内容（client_batch_id 重放判断用）：(goods_id, sorted_quantity, damage_quantity)"""
        return [(d.goods_id, d.sorted_quantity or 0, d.damage_quantity or 0, d.lot_id or 0, d.rejected_quantity or 0, d.rejection_reason or '', d.concession_reason or '') for d in batch.details]

    @staticmethod
    def _parse_batch_details(data: dict) -> list:
        """校验并解析批次请求里的 details → [(goods_id, sorted_quantity, damage_quantity), ...]"""
        details_data = data.get("details") or []
        if not isinstance(details_data, list):
            raise BadRequestException("'details' must be a list (empty is allowed)", 16015)
        return [SortingTaskService._detail_quantities(item) for item in details_data]

    @staticmethod
    @transactional
    def create_batch(task_or_id: int | SortingTask, data: dict, operator_id: int):
        """创建批次并返回它（submit_batch 的简写；client_batch_id 重放时返回已存在的批次）"""
        return SortingTaskService.submit_batch(task_or_id, data, operator_id)[0]

    @staticmethod
    @transactional
    def submit_batch(task_or_id: int | SortingTask, data: dict, operator_id: int, *,
                     reviewing_overage=False) -> tuple[SortingBatch, bool]:
        """
        同时适用于：
        1) 只创建批次
        2) 创建批次并批量添加 SortingTaskDetail

        统一规则： 仅当 SortingTask.status == 'in_progress' 才允许操作。

        data 示例:
            {
                "operation_time": "2025-02-01T08:00:00",  # 可选
                "remark": "备注信息",                     # 可选
                "details": [
                    {
                        "goods_id": 1,
                        "sorted_quantity": 10,
                        "damage_quantity": 1,
                        ...
                    },
                    ...
                ]
            }
        如果 data 内部没有 "details" 或其为空数组，表示仅创建批次。
        明细里的 goods 必须在 ASN 明细内，且累计（合格 + 损坏）不得超过 ASN 计划量。
        可选 client_batch_id：同一任务下重复提交同一个 id 不会重复记数（见 common/batch_idempotency.py，B-102）。
        返回: (batch, created)——created=False 表示按 client_batch_id 重放了已存在的批次（接口返回 200）
        """

        # 先锁 ASN、再锁任务并重读：并发追加串行执行，「不超计划量」校验看到前一个请求已提交的明细；
        # client_batch_id 也在锁内查重（重复提交排在前一个请求提交之后，能看到它建的批次）
        task = SortingTaskService._lock(task_or_id)
        client_batch_id = parse_client_batch_id(data)
        existing = find_batch(SortingBatch, 'sorting_task_id', task.id, client_batch_id)
        if existing is not None:
            return replay_or_conflict(existing, client_batch_id, SortingTaskService._batch_rows,
                                      SortingTaskService._parse_batch_details(data)), False

        # 统一只允许在 in_progress 状态创建（批次 + 明细）
        if task.status != 'in_progress':
            raise BadRequestException("Cannot create a batch or details in a non-in-progress Sorting Task", 16012)

        # 先做权威校验：累计分拣量（现有 + 本次）不得超过 ASN 计划量，阻止重复 / 超量提交
        parsed_details = SortingTaskService._parse_batch_details(data)
        incoming_by_goods = {}
        for goods_id, sorted_quantity, damage_quantity, lot_id, rejected_quantity, rejection_reason, concession_reason in parsed_details:
            if sorted_quantity+damage_quantity > 0:
                assert_receivable(goods_id, lot_id or None, task.asn.warehouse_id, concession_reason)
            incoming_by_goods[goods_id] = incoming_by_goods.get(goods_id, 0) + sorted_quantity + damage_quantity + rejected_quantity
        SortingTaskService._assert_within_planned(task, incoming_by_goods, reviewing_overage=reviewing_overage)

        # 1) 创建批次
        new_batch = SortingBatch(
            sorting_task_id=task.id,
            client_batch_id=client_batch_id,
            operator_id=operator_id,
            operation_time=SortingTaskService._parse_datetime(data.get('operation_time'), task.asn) or clock.now(),
            remark=data.get('remark', '')
        )
        if reviewing_overage:
            # The enclosing completion holds the ASN and task locks and must roll the batch back with the task.
            # On SQLite a first write inside a savepoint can survive a later outer rollback.
            db.session.add(new_batch)
            db.session.flush()
        else:
            new_batch, created = insert_batch(
                new_batch, batch_model=SortingBatch, task_fk='sorting_task_id', task_id=task.id,
                client_batch_id=client_batch_id, existing_rows=SortingTaskService._batch_rows,
                incoming_rows=parsed_details,
            )
            if not created:
                return new_batch, False

        # 2) 如果有 details，就批量创建 detail
        for goods_id, sorted_quantity, damage_quantity, lot_id, rejected_quantity, rejection_reason, concession_reason in parsed_details:
            detail_obj = SortingTaskDetail(
                sorting_task_id=task.id,
                batch_id=new_batch.id,
                goods_id=goods_id,
                lot_id=lot_id or None,
                sorted_quantity=sorted_quantity,
                damage_quantity=damage_quantity,
            rejected_quantity=rejected_quantity, rejection_reason=rejection_reason or None, concession_reason=concession_reason or None,
                operator_id=operator_id
            )
            db.session.add(detail_obj)
        db.session.flush()

        # db.session.commit()
        return new_batch, True

    @staticmethod
    @transactional
    def update_batch(task_or_id: int | SortingTask, batch_id: int, data: dict) -> SortingBatch:
        """
        更新已有 SortingBatch
        - 仅当 SortingTask 处于 in_progress 时允许更新
        """
        task = SortingTaskService._get_instance(task_or_id)
        if task.status != 'in_progress':
            raise BadRequestException("Cannot update a batch in a non-in-progress Sorting Task", 16013)

        batch = SortingTaskService.get_batch(task.id, batch_id)

        if 'operation_time' in data:
            batch.operation_time = SortingTaskService._parse_datetime(data['operation_time'], task.asn) or batch.operation_time
        if 'remark' in data:
            batch.remark = data['remark']

        # db.session.commit()
        return batch

    @staticmethod
    @transactional
    def delete_batch(task_or_id: int | SortingTask, batch_id: int):
        """
        删除指定的 SortingBatch
        - 仅当 SortingTask 处于 in_progress 时允许删除
        - 批次下的 SortingTaskDetail 一并删除（批次 → 明细的 ORM 关系没有级联，直接删批次会把明细 batch_id 置空撞 NOT NULL 变 500）
        - 分拣中的明细还没动库存（完成时才记 sorted_stock），删掉后 ASN 的累计分拣量随之减少，无库存要回滚
        """
        task = SortingTaskService._lock(task_or_id)
        if task.status != 'in_progress':
            raise BadRequestException("Cannot delete a batch in a non-in-progress Sorting Task", 16014)

        batch = SortingTaskService.get_batch(task.id, batch_id)
        delete_batch_with_details(task, batch, SortingTaskDetail, 'task_details')
        # db.session.commit()


    @staticmethod
    @transactional
    def process_task(task_or_id: int | SortingTask, operator_id: int) -> SortingTask:
        """
        更新 SortingTask 的状态为 in_progress
        """
        task = SortingTaskService._lock(task_or_id)

        if task.status != 'pending':
            raise BadRequestException("Cannot process a non-pending Sorting Task", 16007)

        task = SortingTaskService._update_task_status(task, 'in_progress', operator_id)
        return task


    @staticmethod
    @transactional
    def complete_task(task_or_id: int | SortingTask, operator_id: int, confirmation=None) -> SortingTask:
        """
        Complete sorting and its ASN, optionally with the final draft batch.
        An unconfirmed variance rolls back the draft batch and leaves the task open.
        """
        # 先锁 ASN、再锁任务并重读状态：并发的重复完成在这里挡下，不会再记一遍 sorted_stock
        task = SortingTaskService._lock(task_or_id)
        if task.status != 'in_progress':
            raise BadRequestException("Cannot complete a non-in_progress Sorting Task", 16008)

        confirmation = {} if confirmation is None else confirmation
        if not isinstance(confirmation, dict):
            raise BadRequestException('Invalid sorting completion payload')
        reviewing = any(field in confirmation for field in ('batch', 'variances', 'variance_reason', 'review_variance'))
        batch = confirmation.get('batch')
        if batch is not None:
            if not isinstance(batch, dict) or not batch.get('details'):
                raise BadRequestException('A completion batch must contain sorting details', field='batch')
            # The task and ASN are already locked. Any later failure rolls this draft back too.
            SortingTaskService.submit_batch(task, batch, operator_id, reviewing_overage=True)
        variances = SortingTaskService._assert_within_planned(task, reviewing_overage=batch is not None)
        assert_capturable_on_complete(task.asn)
        reason = confirmation.get('variance_reason')
        if reviewing and variances and (confirmation.get('variances') != variances
                                        or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500):
            raise ConflictException('Review the receiving quantity differences before completing sorting', 17030,
                                    details={'variances': variances})
        if not variances and confirmation.get('variances'):
            raise ConflictException('Receiving quantities have changed. Review the updated numbers', 17030,
                                    details={'variances': []})
        if reviewing and variances:
            task.variance_reason = reason.strip()
        task = SortingTaskService._update_task_status(task, 'completed', operator_id)

        # 更新 ASN Detail 的数量字段
        ASNService.complete_asn(task.asn)

        return task

    @staticmethod
    @transactional
    def resolve_variance(task_or_id, operator_id, data):
        """Retain the original quantities and record how the discrepancy was handled."""
        task = SortingTaskService._lock(task_or_id)
        if not task.has_variance:
            raise BadRequestException('This task has no completed receiving quantity difference')
        if task.variance_resolved_at:
            raise ConflictException('This receiving quantity difference has already been resolved', 17031)
        note = data.get('note') if isinstance(data, dict) else None
        if not isinstance(note, str) or not 1 <= len(note.strip()) <= 500:
            raise BadRequestException('Enter a resolution note of 1 to 500 characters', field='note')
        task.variance_resolution = note.strip()
        task.variance_resolved_by = operator_id
        task.variance_resolved_at = clock.now()
        return task

    @staticmethod
    @transactional
    def create_sorting_task_from_asn(asn_id: int) -> SortingTask:
        """
        根据 ASN 及其明细自动生成一个 Sorting Task。
        （本示例只生成主 Task，不自动生成 SortingTaskDetail。）
        """
        asn = ASNService.get_asn(asn_id)
        if not asn.details:
            raise BadRequestException("ASN has no details to create a Sorting Task.", 16016)

        sorting_task = SortingTask(
            asn_id=asn_id,
            status='pending',
            created_by=asn.created_by
        )
        db.session.add(sorting_task)
        # db.session.commit()
        return sorting_task

    @staticmethod
    def get_sorting_monthly_stats(months=6, filters=None):
        """获取最近N个月各状态Sorting统计（支持仓库过滤）
        Args:
            months (int): 统计月份数（默认6个月）
            filters (dict): 过滤条件字典，可包含：
                - warehouse_id: 单个仓库ID
                - warehouse_ids: 多个仓库ID列表
        Returns:
            list: 符合前端图表要求的数据序列
        """
        # 计算时间范围
        end_date = clock.stats_now(filters)
        start_date = end_date - relativedelta(months=months-1)
        start_date = start_date.replace(day=1, hour=0, minute=0, second=0)

        # 构建基础查询
        query = SortingTask.query.with_entities(
            extract('year', SortingTask.created_at).label('year'),
            extract('month', SortingTask.created_at).label('month'),
            func.sum(
                case((SortingTask.status == 'pending', 1), else_=0)
            ).label('pending'),
            func.sum(
                case((SortingTask.status == 'in_progress', 1), else_=0)
            ).label('in_progress'),
            func.sum(
                case((SortingTask.status == 'completed', 1), else_=0)
            ).label('completed')
        ).filter(
            SortingTask.created_at >= start_date,
            SortingTask.is_active == True  # 过滤有效单据
        )

        # 动态添加仓库过滤条件
        # （SortingTask 没有 sorting_type 字段，原来的 sorting_type 过滤会 500，已去掉，B-104）
        if filters:
            if filters.get('warehouse_id') or filters.get('warehouse_ids'):
                query = query.join(ASN, SortingTask.asn_id == ASN.id)

            # 处理单个仓库ID和多个仓库ID的情况
            if filters.get('warehouse_id'):
                query = query.filter(ASN.warehouse_id == filters['warehouse_id'])
            if filters.get('warehouse_ids'):
                query = query.filter(ASN.warehouse_id.in_(filters['warehouse_ids']))

        # 分组和排序保持不变
        query = query.group_by('year', 'month').order_by('year', 'month')

        # 执行查询并格式化为字典
        raw_data = {
            f"{int(row.year)}-{int(row.month):02d}": {
                'pending': row.pending or 0,
                'in_progress': row.in_progress or 0,
                'completed': row.completed or 0
            } for row in query.all()
        }

        # 生成完整月份序列（处理空数据月份）
        date_series = []
        current = start_date.replace(day=1)
        while current <= end_date:
            date_series.append(current.strftime("%Y-%m"))
            current += relativedelta(months=1)

        # 按前端要求构建数据结构
        status_order = ['pending', 'in_progress', 'completed']
        return [{
            "name": status.capitalize(),
            "data": [
                raw_data.get(month, {}).get(status, 0)
                for month in date_series[-months:]  # 取最近N个月
            ]
        } for status in status_order]

    @staticmethod
    def get_status_overview(filters=None):
        """获取各状态ASN在当前月、前一个月和去年同月的统计"""
        now = clock.stats_now(filters)
        current_year = now.year
        current_month = now.month

        # 时间范围计算（优化闰月处理）
        prev_month_date = (now.replace(day=1) - timedelta(days=1)).replace(day=1)
        prev_month_year = prev_month_date.year
        prev_month_month = prev_month_date.month

        # 构建动态条件生成器（复用代码）
        def build_case(target_year, target_month):
            return case(
                (and_(
                    db.extract('year', SortingTask.created_at) == target_year,
                    db.extract('month', SortingTask.created_at) == target_month
                ), 1),
                else_=0
            )

        # 重构查询语句
        query = SortingTask.query.with_entities(
            SortingTask.status,
            func.sum(build_case(current_year, current_month)).label('current_month'),
            func.sum(build_case(prev_month_year, prev_month_month)).label('previous_month'),
            func.sum(build_case(current_year-1, current_month)).label('last_year')
        ).filter(
            SortingTask.is_active == True
        )

        # 动态添加仓库过滤条件
        if filters:
            if filters.get('warehouse_id') or filters.get('warehouse_ids'):
                query = query.join(ASN, SortingTask.asn_id == ASN.id)

            # 处理单个仓库ID和多个仓库ID的情况
            if filters.get('warehouse_id'):
                query = query.filter(ASN.warehouse_id == filters['warehouse_id'])
            if filters.get('warehouse_ids'):
                query = query.filter(ASN.warehouse_id.in_(filters['warehouse_ids']))

        # 执行查询（建议添加缓存机制）
        raw_data = {
            row.status: row for row in query.group_by(SortingTask.status).all()
        }

        # 结果集构建（确保状态顺序）
        return [{
            "name": status,
            "current_month": getattr(raw_data.get(status), 'current_month', 0),
            "previous_month": getattr(raw_data.get(status), 'previous_month', 0),
            "last_year": getattr(raw_data.get(status), 'last_year', 0)
        } for status in SortingTask.SORTING_TASK_STATUSES]
