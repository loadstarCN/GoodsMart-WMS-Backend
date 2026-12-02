from extensions.error import BadRequestException, NotFoundException
from .helpers import *
from warehouse.sorting.services import SortingTaskService


def _new_sorting_task(asn_id, user_id):
    """直接写库造一个 pending 分拣任务（手工新建接口 / create_task 已去掉，任务只由 ASN 收货自动生成）"""
    task = SortingTask(asn_id=asn_id, status='pending', is_active=True, created_by=user_id)
    db.session.add(task)
    db.session.commit()
    return task


def test_sorting_short_receipt_requires_current_review_and_can_be_resolved(client, access_token):
    from tests.test_inventory_guards import _create_asn, _h, _ok, _task_ids, _world

    world = _world(client)
    asn_id = _create_asn(client, access_token, world, [(world['g1'], 5), (world['g2'], 2)])
    headers = _h(access_token)
    _ok(client.put(f'/asn/{asn_id}/receive/', headers=headers))
    task = _task_ids(client, SortingTask, asn_id=asn_id, is_active=True)[0]
    base = f'/sorting/{task}'
    _ok(client.put(base + '/process/', headers=headers))

    def save(quantity):
        _ok(client.post(base + '/batches/', json={'details': [
            {'goods_id': world['g1'], 'sorted_quantity': quantity, 'damage_quantity': 0},
        ]}, headers=headers))

    save(3)
    denied = client.put(base + '/complete/', headers=headers, json={'review_variance': True})
    assert denied.status_code == 409 and denied.json['code'] == 17030
    first_review = denied.json['details']['variances']
    assert first_review == [
        dict(goods_id=world['g1'], planned=5, received=3, rejected=0),
        dict(goods_id=world['g2'], planned=2, received=0, rejected=0),
    ]
    assert _ok(client.get(f'/asn/{asn_id}', headers=headers))['status'] == 'received'
    save(1)
    changed = client.put(base + '/complete/', headers=headers,
                         json=dict(variances=first_review, variance_reason='Supplier confirmed shortage'))
    assert changed.status_code == 409 and changed.json['details']['variances'][0]['received'] == 4
    latest = changed.json['details']['variances']
    assert client.put(base + '/complete/', headers=headers, json=dict(variances=latest)).status_code == 409
    done = _ok(client.put(base + '/complete/', headers=headers,
                          json=dict(variances=latest, variance_reason='Supplier confirmed shortage')))
    assert done['status'] == 'completed' and done['has_variance']
    assert done['variance_reason'] == 'Supplier confirmed shortage'
    assert {row['goods_id']: row['actual_quantity'] for row in done['asn']['details']} == {
        world['g1']: 4, world['g2']: 0,
    }
    reviewed = _ok(client.post(base + '/variance-resolution', headers=headers, json={'note': 'Supplier issued a credit'}))
    assert reviewed['variance_resolved_at'] and reviewed['variance_resolved_by']
    assert reviewed['variance_resolution'] == 'Supplier issued a credit'
    assert client.post(base + '/variance-resolution', headers=headers, json={'note': 'Overwrite'}).status_code == 409


def test_confirmed_overage_posts_once_against_original_asn(client, access_token):
    from tests.test_inventory_guards import _create_asn, _h, _ok, _task_ids, _world

    world = _world(client)
    goods = world['g1']
    asn_id = _create_asn(client, access_token, world, [(goods, 5)])
    headers = _h(access_token)
    _ok(client.put(f'/asn/{asn_id}/receive/', headers=headers))
    task = _task_ids(client, SortingTask, asn_id=asn_id, is_active=True)[0]
    base = f'/sorting/{task}'
    _ok(client.put(base + '/process/', headers=headers))
    batch = {'client_batch_id': 'review-overage', 'details': [
        {'goods_id': goods, 'sorted_quantity': 6, 'damage_quantity': 1},
    ]}
    straight = client.post(base + '/batches/', json=batch, headers=headers)
    assert straight.status_code == 400 and straight.json['code'] == 16062

    preview = client.put(base + '/complete/', json={'batch': batch}, headers=headers)
    assert preview.status_code == 409 and preview.json['code'] == 17030
    variances = preview.json['details']['variances']
    assert variances == [dict(goods_id=goods, planned=5, received=7, rejected=0)]
    assert _ok(client.get(base + '/batches/', headers=headers)) == []
    request = dict(batch=batch, variances=variances, variance_reason='Counted seven units in the original shipment')
    done = _ok(client.put(base + '/complete/', json=request, headers=headers))
    assert done['asn_id'] == asn_id and done['asn']['details'][0]['actual_quantity'] == 7
    assert client.put(base + '/complete/', json=request, headers=headers).status_code == 400
    assert len(_ok(client.get(base + '/batches/', headers=headers))) == 1
    pending = _ok(client.get(f'/inventory/goods/{goods}/warehouse/{world["wh"]}/pending-lots', headers=headers))['items']
    assert [(row['asn_id'], row['sorted_stock'], row['sorted_damage_stock']) for row in pending] == [(asn_id, 7, 1)]

# ---------------------------------------------------------
# 测试视图层 (views.py) 逻辑的用例
# ---------------------------------------------------------

def test_create_sorting_task(client, access_token):
    """
    手工新建分拣任务的接口已去掉（B-81）：POST /sorting/ → 405，不会建任务
    """
    with client.application.app_context():
        before = SortingTask.query.count()
    response = client.post(
        '/sorting/',
        headers={'Authorization': f'Bearer {access_token}'},
        json={
            "asn_id": 1,
            "status": "pending",
            "is_active": True,
        }
    )
    assert response.status_code == 405
    with client.application.app_context():
        assert SortingTask.query.count() == before


def test_get_sorting_tasks(client, access_token):
    """
    测试获取 SortingTask 列表 (GET /sorting/)
    """
    response = client.get(
        '/sorting/?page=1&per_page=10',
        headers={'Authorization': f'Bearer {access_token}'}
    )
    assert response.status_code == 200
    data = response.get_json()
    assert 'items' in data
    assert data['total'] >= 1


def test_get_sorting_task_detail(client, access_token):
    """
    测试获取单个 SortingTask (GET /sorting/<task_id>)
    """
    with client.application.app_context():
        task = get_sorting_task()
        assert task is not None
        task_id = task.id

    response = client.get(
        f'/sorting/{task_id}',
        headers={'Authorization': f'Bearer {access_token}'}
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data['id'] == task_id
    # 验证其他关键字段
    assert data['status'] == task.status


def test_update_sorting_task(client, access_token):
    """
    测试更新 Sorting Task (PUT /sorting/<task_id>)
    """
    with client.application.app_context():
        task = get_sorting_task()
        assert task is not None
        task_id = task.id

    response = client.put(
        f'/sorting/{task_id}',
        headers={'Authorization': f'Bearer {access_token}'},
        json={
            "status": "completed",
            "is_active": False
        }
    )
    assert response.status_code == 200
    data = response.get_json()
    # status / is_active 只能经 process / complete 动作端点变更，PUT 里传了也被忽略（B-12）
    assert data['status'] == "pending"
    assert data['is_active'] is True


def test_delete_sorting_task(client, access_token):
    """
    测试删除 Sorting Task (DELETE /sorting/<task_id>)
    """
    with client.application.app_context():
        task = get_sorting_task()
        task_id = task.id

    response = client.delete(
        f'/sorting/{task_id}',
        headers={'Authorization': f'Bearer {access_token}'}
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data['message'] == "Sorting Task deleted successfully"

    # 再次查询数据库，确认已删除
    with client.application.app_context():
        deleted_task = get_sorting_task_by_id(task_id)
        assert deleted_task is None


# ---------------------------
# 下面开始测试 TaskDetail 的相关操作
# ---------------------------

def test_get_sorting_task_details_list(client, access_token):
    """
    测试获取 Sorting Task 下所有 SortingTaskDetail (GET /sorting/<task_id>/details/)
    由于Fixture中并未创建 detail，这里需要先创建后再测试获取
    """
    with client.application.app_context():
        operator_id = get_operator_user().id
        task = get_sorting_task()
        # 先把任务从 pending => in_progress
        SortingTaskService.process_task(task.id,operator_id)
        # 再创建一个 batch，获取 batch_id
        
        new_batch = SortingTaskService.create_batch(task.id, {}, operator_id)
        # 再创建detail
        SortingTaskService.create_task_detail(
            task_id=task.id,
            data={
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 5,
                "damage_quantity": 0
            },
            created_by_id=operator_id
        )

        # 调用接口获取
        response = client.get(
            f'/sorting/{task.id}/details/',
            headers={'Authorization': f'Bearer {access_token}'}
        )
        assert response.status_code == 200
        data = response.get_json()
        assert isinstance(data, list)
        assert len(data) >= 1


def test_create_sorting_task_detail(client, access_token):
    """
    测试创建 SortingTaskDetail (POST /sorting/<task_id>/details/)
    要求：Task 必须 in_progress，且需要 batch_id
    """
    with client.application.app_context():
        operator_id = get_operator_user().id
        # 1) 找一个pending Task
        task = get_sorting_task()
        assert task is not None
        # 2) 切换到 in_progress
        SortingTaskService.process_task(task.id,operator_id)
        # 3) 创建 batch 拿到 batch_id
        
        new_batch = SortingTaskService.create_batch(task.id, {}, operator_id)

        # 4) 发起接口请求创建 detail
        response = client.post(
            f'/sorting/{task.id}/details/',
            headers={'Authorization': f'Bearer {access_token}'},
            json={
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 5,
                "damage_quantity": 1
            }
        )
        assert response.status_code == 201, response.data
        data = response.get_json()
        assert data['batch_id'] == new_batch.id
        assert data['sorted_quantity'] == 5
        assert data['damage_quantity'] == 1


def test_get_sorting_task_detail_item(client, access_token):
    """
    测试获取单个 SortingTaskDetail (GET /sorting/<task_id>/details/<detail_id>)
    """
    with client.application.app_context():
        # 1) 创建新的 in_progress Task + batch + detail
        user = get_operator_user()
        new_task = _new_sorting_task(1, user.id)
        # pending => in_progress
        SortingTaskService.process_task(new_task.id,user.id)
        new_batch = SortingTaskService.create_batch(new_task.id, {}, user.id)
        detail_obj = SortingTaskService.create_task_detail(
            new_task.id,
            {
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 10,
                "damage_quantity": 2
            },
            user.id
        )
        # detail_obj 已创建

        # 接口请求
        response = client.get(
            f'/sorting/{new_task.id}/details/{detail_obj.id}',
            headers={'Authorization': f'Bearer {access_token}'}
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data['id'] == detail_obj.id
        assert data['batch_id'] == new_batch.id
        assert data['sorted_quantity'] == 10


def test_update_sorting_task_detail(client, access_token):
    """
    测试更新 SortingTaskDetail (PUT /sorting/<task_id>/details/<detail_id>)
    必须 in_progress
    """
    with client.application.app_context():
        user = get_operator_user()
        # 创建新的 Task => in_progress => batch => detail
        new_task = _new_sorting_task(1, user.id)
        SortingTaskService.process_task(new_task.id,user.id)
        new_batch = SortingTaskService.create_batch(new_task.id, {}, user.id)
        detail_obj = SortingTaskService.create_task_detail(
            new_task.id,
            {
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 10,
                "damage_quantity": 2
            },
            user.id
        )

        response = client.put(
            f'/sorting/{new_task.id}/details/{detail_obj.id}',
            headers={'Authorization': f'Bearer {access_token}'},
            json={
                "sorted_quantity": 99,
                "damage_quantity": 10
            }
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data['sorted_quantity'] == 99
        assert data['damage_quantity'] == 10


def test_edit_rejects_stale_sorting_snapshot(client, access_token):
    with client.application.app_context():
        user = get_operator_user()
        task = _new_sorting_task(1, user.id)
        SortingTaskService.process_task(task.id, user.id)
        batch = SortingTaskService.create_batch(task.id, {}, user.id)
        original = dict(sorted_quantity=10, damage_quantity=2, rejected_quantity=0)
        detail = SortingTaskService.create_task_detail(task.id, dict(original, goods_id=1, batch_id=batch.id), user.id)
        url = f'/sorting/{task.id}/details/{detail.id}'

    headers = {'Authorization': f'Bearer {access_token}'}
    def save(quantity, expected):
        return client.put(url, headers=headers, json={'sorted_quantity': quantity, 'expected_quantities': expected})

    assert save(11, original).status_code == 200
    conflict = save(12, original)
    assert conflict.status_code == 409 and conflict.json['code'] == 17035
    assert client.get(url, headers=headers).json['sorted_quantity'] == 11
    assert save(12, {'sorted_quantity': 11}).status_code == 400
    assert save(12, dict(original, sorted_quantity=11)).status_code == 200
    rejected = dict(sorted_quantity=11, damage_quantity=2, rejected_quantity=1)
    assert client.put(url, headers=headers, json=dict(rejected, rejection_reason='Broken seal',
                      expected_quantities=dict(original, sorted_quantity=12))).status_code == 200
    reason_edit = dict(rejected, expected_quantities=rejected, expected_rejection_reason='Broken seal')
    assert client.put(url, headers=headers, json=dict(reason_edit, rejection_reason='Expired')).status_code == 200
    conflict = client.put(url, headers=headers, json=dict(reason_edit, rejection_reason='Wrong goods'))
    assert conflict.status_code == 409 and conflict.json['code'] == 17035
    assert client.get(url, headers=headers).json['rejection_reason'] == 'Expired'


def test_delete_sorting_task_detail(client, access_token):
    """
    测试删除 SortingTaskDetail (DELETE /sorting/<task_id>/details/<detail_id>)
    现在也必须在 in_progress 状态才能删除
    """
    with client.application.app_context():
        user = get_operator_user()
        new_task = _new_sorting_task(1, user.id)
        SortingTaskService.process_task(new_task.id,user.id)  # => in_progress
        new_batch = SortingTaskService.create_batch(new_task.id, {}, user.id)
        detail_obj = SortingTaskService.create_task_detail(
            new_task.id,
            {
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 3,
                "damage_quantity": 0
            },
            user.id
        )
        detail_id = detail_obj.id

        response = client.delete(
            f'/sorting/{new_task.id}/details/{detail_id}',
            headers={'Authorization': f'Bearer {access_token}'}
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data['message'] == "Sorting Task Detail deleted successfully"

        # 再次查询，验证删除
        with client.application.app_context():
            deleted_detail = get_sorting_task_detail_by_id(detail_id)
            assert deleted_detail is None


# ---------------------------------------------------------
# 以下为直接测试服务层 (services.py) 逻辑的用例
# ---------------------------------------------------------

def test_sorting_task_service_get_task(client):
    """
    测试 get_task 方法
    """
    with client.application.app_context():
        task = get_sorting_task()
        found_task = SortingTaskService.get_task(task.id)
        assert found_task.id == task.id


def test_sorting_task_service_create_task(client):
    """
    服务层不再提供 create_task（B-81）：分拣任务只由 ASN 收货时 create_sorting_task_from_asn 生成
    """
    with client.application.app_context():
        assert not hasattr(SortingTaskService, 'create_task')
        new_task = SortingTaskService.create_sorting_task_from_asn(1)
        db.session.commit()
        assert new_task.id is not None
        # 验证其他关键字段
        assert new_task.status == "pending"
        assert new_task.is_active is True


def test_sorting_task_service_update_task(client):
    """
    测试通过服务层更新 SortingTask
    """
    with client.application.app_context():
        task = get_sorting_task()
        assert task is not None

        updated_task = SortingTaskService.update_task(task.id, {
            "status": "completed",
            "is_active": False
        })
        # 过程字段不接受客户端输入（B-12）
        assert updated_task.status == "pending"
        assert updated_task.is_active is True


def test_sorting_task_service_delete_task(client):
    """
    测试通过服务层删除 SortingTask
    """
    with client.application.app_context():
        task = get_sorting_task()
        task_id = task.id
        SortingTaskService.delete_task(task_id)

        deleted_task = get_sorting_task_by_id(task_id)
        assert deleted_task is None


def test_sorting_task_service_get_task_detail(client):
    """
    测试 get_task_detail 方法
    """
    with client.application.app_context():
        # 创建一个 in_progress Task + batch + detail
        user = get_operator_user()
        new_task = _new_sorting_task(1, user.id)
        SortingTaskService.process_task(new_task.id,user.id)
        new_batch = SortingTaskService.create_batch(new_task.id, {}, user.id)
        detail_obj = SortingTaskService.create_task_detail(
            new_task.id,
            {
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 5,
                "damage_quantity": 0
            },
            user.id
        )
        found_detail = SortingTaskService.get_task_detail(new_task.id, detail_obj.id)
        assert found_detail.id == detail_obj.id

        # 测试不存在时抛出 NotFound
        with pytest.raises(NotFoundException):
            SortingTaskService.get_task_detail(new_task.id, 999)


def test_sorting_task_service_create_task_detail(client):
    """
    测试通过服务层创建 SortingTaskDetail
    """
    with client.application.app_context():
        user = get_operator_user()
        # 先创建 in_progress Task
        new_task = _new_sorting_task(1, user.id)
        SortingTaskService.process_task(new_task.id,user.id)
        # 创建 batch
        new_batch = SortingTaskService.create_batch(new_task.id, {}, user.id)

        new_detail = SortingTaskService.create_task_detail(
            task_id=new_task.id,
            data={"batch_id": new_batch.id, "goods_id": 1, "sorted_quantity": 10, "damage_quantity": 2},
            created_by_id=user.id
        )
        assert new_detail.id is not None
        assert new_detail.sorted_quantity == 10
        assert new_detail.damage_quantity == 2


def test_sorting_task_service_update_task_detail(client):
    """
    测试通过服务层更新 SortingTaskDetail
    """
    with client.application.app_context():
        user = get_operator_user()
        # 创建 in_progress Task + batch + detail
        new_task = _new_sorting_task(1, user.id)
        SortingTaskService.process_task(new_task.id,user.id)
        new_batch = SortingTaskService.create_batch(new_task.id, {}, user.id)
        detail_obj = SortingTaskService.create_task_detail(
            task_id=new_task.id,
            data={
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 10,
                "damage_quantity": 2
            },
            created_by_id=user.id
        )

        # 更新（ASN 明细计划量 1000，累计 900 + 99 未超量）
        updated_detail = SortingTaskService.update_task_detail(
            new_task.id,
            detail_obj.id,
            {"sorted_quantity": 900, "damage_quantity": 99}
        )
        assert updated_detail.sorted_quantity == 900
        assert updated_detail.damage_quantity == 99

        # 超过 ASN 计划量则拒绝（B-13）
        with pytest.raises(BadRequestException) as excinfo:
            SortingTaskService.update_task_detail(
                new_task.id, detail_obj.id, {"sorted_quantity": 1000, "damage_quantity": 1}
            )
        assert excinfo.value.biz_code == 16062


def test_sorting_task_service_delete_task_detail(client):
    """
    测试通过服务层删除 SortingTaskDetail
    要求 in_progress 状态
    """
    with client.application.app_context():
        user = get_operator_user()
        new_task = _new_sorting_task(1, user.id)
        SortingTaskService.process_task(new_task.id,user.id)
        new_batch = SortingTaskService.create_batch(new_task.id, {}, user.id)
        detail_obj = SortingTaskService.create_task_detail(
            new_task.id,
            {
                "batch_id": new_batch.id,
                "goods_id": 1,
                "sorted_quantity": 3,
                "damage_quantity": 0
            },
            user.id
        )
        detail_id = detail_obj.id

        SortingTaskService.delete_task_detail(new_task.id, detail_id)
        assert get_sorting_task_detail_by_id(detail_id) is None


def test_sorting_task_service__update_task_status(client):
    """
    测试 _update_task_status 方法
    """
    with client.application.app_context():
        user = get_operator_user()
        task = get_sorting_task()
        updated_task = SortingTaskService._update_task_status(task, "completed",user.id)
        assert updated_task.status == "completed"


def test_sorting_task_service_create_sorting_task_from_asn(client):
    """
    测试 create_sorting_task_from_asn 方法
    """
    with client.application.app_context():
        # 需要一个已存在的 ASN
        asn = get_asn()
        if not asn:
            pytest.skip("需要至少一个 ASN 才能测试 create_sorting_task_from_asn")

        new_task = SortingTaskService.create_sorting_task_from_asn(asn.id)
        assert new_task.id is not None
        assert new_task.asn_id == asn.id


def test_list_batches_empty(client, access_token):
    """
    初始情况下(无batch), 测试 GET /sorting/<task_id>/batches/
    """
    with client.application.app_context():
        # 1) 找一个 SortingTask, 并把它置为 in_progress
        admin_user = get_operator_user()
        task = get_sorting_task()
        SortingTaskService.process_task(task.id, operator_id=admin_user.id)
        task_id = task.id

    # 2) 调用接口获取批次列表(此时应为空)
    response = client.get(
        f'/sorting/{task_id}/batches/',
        headers={'Authorization': f'Bearer {access_token}'}
    )
    assert response.status_code == 200
    data = response.get_json()
    # 你在视图代码中用的是 marshal_list_with(sorting_batch_model)，这里应返回一个list
    assert isinstance(data, list)
    assert len(data) == 0

def test_create_batch(client, access_token):
    """
    测试 POST /sorting/<task_id>/batches/ 
    - 创建新的 batch (不带 details)
    - Task 必须在 in_progress
    """
    with client.application.app_context():
        admin_user = get_operator_user()
        # 拿一个Task, 并置为in_progress
        task = get_sorting_task()
        SortingTaskService.process_task(task.id, operator_id=admin_user.id)
        task_id = task.id

    # 发起接口请求创建batch
    request_json = {
        "operation_time": "2025-02-01T08:00:00",
        "remark": "Test batch creation"
    }

    response = client.post(
        f'/sorting/{task_id}/batches/',
        headers={'Authorization': f'Bearer {access_token}'},
        json=request_json
    )
    assert response.status_code == 201
    data = response.get_json()
    # 验证返回的 batch 数据结构
    assert data['remark'] == "Test batch creation"
    # operation_time 返回的格式(可能带时区)，可以做一下startswith的判断
    # 或者只验证不是None

def test_create_batch_with_details(client, access_token):
    """
    测试通过 POST /sorting/<task_id>/batches/
    同时创建 batch + details
    注意: details 里要有 asn_detail_id, sorted_quantity 等
    """
    with client.application.app_context():
        admin_user = get_operator_user()
        task = get_sorting_task()
        # 切到 in_progress
        SortingTaskService.process_task(task.id, operator_id=admin_user.id)
        task_id = task.id

    request_json = {
        "operation_time": "2025-02-02T09:00:00",
        "remark": "Batch with details",
        "details": [
            {
                "goods_id": 1,
                "sorted_quantity": 5,
                "damage_quantity": 1
            },
            {
                "goods_id": 2,
                "sorted_quantity": 10,
                "damage_quantity": 0
            }
        ]
    }

    response = client.post(
        f'/sorting/{task_id}/batches/',
        headers={'Authorization': f'Bearer {access_token}'},
        json=request_json
    )
    assert response.status_code == 201, response.data
    data = response.get_json()
    assert data['remark'] == "Batch with details"
    # 若返回不包含 details, 只包含 batch 本身也正常
    # 关键是要验证这条 batch 确实创建成功, detail 也已插入

    with client.application.app_context():
        # 查询数据库验证 details
        created_batch = get_sorting_batch_by_id(data['id'])
        assert created_batch is not None
        assert len(created_batch.details) == 2

def test_get_single_batch(client, access_token):
    """
    测试 GET /sorting/<task_id>/batches/<batch_id>/
    """
    with client.application.app_context():
        admin_user = get_operator_user()
        # 创建 task in_progress + batch
        task = get_sorting_task()
        SortingTaskService.process_task(task.id, operator_id=admin_user.id)
        batch = SortingTaskService.create_batch(task.id, 
                    {"remark": "Single batch"}, admin_user.id)
        task_id = task.id
        batch_id = batch.id

    response = client.get(
        f'/sorting/{task_id}/batches/{batch_id}',
        headers={'Authorization': f'Bearer {access_token}'}
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data['id'] == batch_id
    assert data['remark'] == "Single batch"

def test_update_batch(client, access_token):
    """
    测试 PUT /sorting/<task_id>/batches/<batch_id>/
    - 只能在 in_progress 时更新
    """
    with client.application.app_context():
        admin_user = get_operator_user()
        task = get_sorting_task()
        SortingTaskService.process_task(task.id, operator_id=admin_user.id)
        batch = SortingTaskService.create_batch(task.id, 
                    {"remark": "old remark"}, admin_user.id)
        task_id = task.id
        batch_id = batch.id

        # 发起更新请求
        response = client.put(
            f'/sorting/{task_id}/batches/{batch_id}',
            headers={'Authorization': f'Bearer {access_token}'},
            json={"remark": "updated remark"}
        )
        assert response.status_code == 200
        data = response.get_json()
        print(data)
        assert data['remark'] == "updated remark"

    # 再查数据库验证
    with client.application.app_context():
        updated_batch = get_sorting_batch_by_id(batch_id)
        assert updated_batch.remark == "updated remark"

def test_delete_batch(client, access_token):
    """
    测试 DELETE /sorting/<task_id>/batches/<batch_id>/
    - 只能在 in_progress 时删除
    """
    with client.application.app_context():
        admin_user = get_operator_user()
        task = get_sorting_task()
        SortingTaskService.process_task(task.id, operator_id=admin_user.id)
        batch = SortingTaskService.create_batch(
            task.id, 
            {"remark": "to-be-deleted"}, 
            admin_user.id
        )
        task_id = task.id
        batch_id = batch.id

    response = client.delete(
        f'/sorting/{task_id}/batches/{batch_id}',
        headers={'Authorization': f'Bearer {access_token}'}
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data['message'] == "Sorting Batch deleted successfully"

    with client.application.app_context():
        deleted_batch = get_sorting_batch_by_id(batch_id)
        assert deleted_batch is None
