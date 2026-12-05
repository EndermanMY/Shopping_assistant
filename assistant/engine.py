from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta

from .models import ACTIVE, CHINA, NeedsHuman, NotReady, OrderResult, Status, TaskConfig


class Engine:
    def __init__(self, store, adapter_factory):
        self.store, self.adapter_factory = store, adapter_factory
        self.job = None
        self.task_id = None
        self.stop_event = asyncio.Event()
        self.subscribers: set[asyncio.Queue] = set()
        self.now = lambda: datetime.now(CHINA)
        self.monotonic = time.monotonic

    def emit(self, event):
        for queue in list(self.subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # The client reloads the durable event log when reconnecting.
                self.subscribers.discard(queue)

    def log(self, task_id, message, level="info"):
        self.emit({"type": "log", "event": self.store.event(task_id, message, level)})

    def state(self, task_id, status, message, **fields):
        task = self.store.update(task_id, status=status, message=message, **fields)
        self.emit({"type": "task", "task": task})
        self.log(task_id, message)
        return task

    @property
    def busy(self):
        return self.job is not None and not self.job.done()

    def start(self, task_id, resume=False):
        if self.busy:
            raise ValueError("已有任务运行，请先停止或等待完成；同一账号串行执行")
        task = self.store.get(task_id)
        if task is None:
            raise ValueError("任务不存在")
        if task["status"] == Status.SUCCEEDED:
            raise ValueError("此任务已创建订单，请直接付款")
        if task["submit_intent"] and not resume:
            raise ValueError("此任务曾尝试提交，只能通过恢复操作先核验订单")
        config = TaskConfig.model_validate(task["config"])
        if not task["submit_intent"] and self.now() >= config.purchase_end:
            raise ValueError("本场次执行窗口已结束，请修改时间并重新启用，不能自动跨日运行")
        if not task["submit_intent"] and self.store.unresolved_submission(config.product.sku, task_id):
            raise ValueError("该商品存在未核验的提交记录（可能已删除），请从已删除任务恢复后仅核验订单")
        self.task_id = task_id
        self.stop_event = asyncio.Event()
        self.state(task_id, Status.PREPARING, "正在检查京东会话、商品与预约资格")
        self.job = asyncio.create_task(self.run(task_id, config))

    async def delay(self, seconds):
        if self.stop_event.is_set():
            raise asyncio.CancelledError
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=max(0.001, seconds))
            raise asyncio.CancelledError
        except asyncio.TimeoutError:
            return

    async def wait_for_start(self, start, monotonic_end=None):
        # Re-read wall time after every wait. A clock correction must not allow
        # checkout/submission before the configured effective start.
        while self.now() < start:
            remaining = (start - self.now()).total_seconds()
            if monotonic_end is not None:
                remaining = min(remaining, monotonic_end - self.monotonic())
                if remaining <= 0:
                    return False
            await self.delay(min(1, remaining))
        return True

    def retry_interval(self, config):
        now = self.now()
        elapsed = (now - config.scheduled_at).total_seconds()
        interval = .5 if elapsed < 5 else 1 if elapsed < 15 else 2
        # An early probe must not push the next check past the actual sale.
        if now < config.scheduled_at:
            interval = min(interval, (config.scheduled_at - now).total_seconds())
        return interval

    async def run(self, task_id, config):
        adapter = self.adapter_factory()
        try:
            stored = self.store.get(task_id)
            if hasattr(adapter, 'on_submit_order'):
                adapter.expected_order_id = stored.get('submission_order_id') or (stored.get('payment_order_id') if config.skip_checks else None)
                def capture_order(order_id):
                    self.store.update(task_id, submission_order_id=order_id)
                    self.log(task_id, f"提交 API 已返回候选订单号 {order_id}，正在核验；尚未报告成功")
                adapter.on_submit_order = capture_order
                adapter.on_diagnostic = lambda message: self.log(task_id, message)
            if hasattr(adapter, 'before_dispatch'):
                def before_dispatch():
                    current = self.store.get(task_id)
                    if not current or not current['submit_intent']:
                        raise NeedsHuman('提交记录未持久化，未派发订单请求')
                    if self.stop_event.is_set():
                        raise NeedsHuman('任务已停止，未派发订单请求')
                    end = config.purchase_end
                    if config.product.sale_end and not config.skip_checks:
                        end = min(end, datetime.fromisoformat(config.product.sale_end))
                    if not config.purchase_start <= self.now() < end or self.monotonic() >= monotonic_end:
                        raise NeedsHuman('已不在本场次执行窗口，未派发订单请求')
                adapter.before_dispatch = before_dispatch
            if stored["submit_intent"]:
                self.state(task_id, Status.VERIFYING, "检测到历史提交记录，先核对订单，禁止自动重复提交")
                since = datetime.fromisoformat(stored["submitted_at"]) if stored.get("submitted_at") else config.scheduled_at
                result = await adapter.verify(config, stored["baseline"] or [], since=since)
                self.finish(task_id, result)
                return
            if config.skip_checks:
                self.log(task_id, '无需条件核对模式已开启：跳过预约资格、商品、数量、地址和金额核对；仍按设定时间仅提交一次，付款手动完成', 'warning')
            elif config.ignore_price:
                self.log(task_id, '此任务已开启无视价格下单：不检查应付金额或预算上限；付款仍由你手动完成', 'warning')
            self.log(task_id, '本任务使用 API 提交，结果不明时不切换通道重试' if config.use_api else '本任务使用页面提交')
            fresh = await adapter.prepare(config)
            if not config.skip_checks and fresh.sale_start and abs((datetime.fromisoformat(fresh.sale_start) - config.scheduled_at).total_seconds()) > 2:
                raise NeedsHuman("商品最新开售时间与任务场次不一致，请更新任务后启动")
            config = config.model_copy(update={"product": fresh})
            self.store.update(task_id, config=config.model_dump(mode="json"))
            if config.skip_checks:
                booking = 'unchecked'
            elif config.reservation_mode == 'preconfirmed':
                booking = 'preconfirmed'
                self.log(task_id, '预约处理为“我已预约/无需预约”：跳过自动预约检查与办理，购买资格仍由京东结算页校验', 'warning')
            elif fresh.reservation_required:
                self.state(task_id, Status.RESERVING, "商品需要预约，正在确认并办理预约")
                booking = await adapter.reserve(config)
            else:
                booking = "not_required"
                self.log(task_id, "商品无需预约，继续准备购物车")
            # Capture known order IDs before the time-critical checkout phase.
            baseline = [] if config.skip_checks else await adapter.baseline(config)
            self.store.update(task_id, baseline=baseline)
            self.state(task_id, Status.CART, '正在准备购物车入口；无需条件核对模式不核对商品数量' if config.skip_checks else "正在将精确规格加入购物车，并确认数量为 1")
            await adapter.prepare_cart(config)
            messages = {
                'unchecked': '无需条件核对模式：等待设定时间，平台预约和库存要求仍由京东决定',
                'preconfirmed': '已按你的确认跳过预约办理，已在购物车等待抢购时间；资格由结算时校验',
                'reminder_set': '开抢提醒已设置，已在购物车等待；资格在结算时校验',
                'not_required': '无需预约，已在购物车等待抢购时间',
            }
            message = messages.get(booking, '预约已确认，已在购物车等待抢购时间')
            self.state(task_id, Status.SCHEDULED, message)
            self.log(task_id, f"实际抢购区间 {config.purchase_start.isoformat(timespec='milliseconds')} 至 {config.purchase_end.isoformat(timespec='milliseconds')}；提前 {config.advance_ms} 毫秒，持续 {config.window_seconds} 秒")
            if hasattr(adapter, 'prepare_checkout') and self.now() < config.purchase_start:
                self.log(task_id, f"结算预检查计划：{config.checkout_prepare_at.isoformat(timespec='milliseconds')} 开始，目标 {config.checkout_ready_by.isoformat(timespec='milliseconds')} 前完成；只准备，不提交")
                await self.wait_for_start(config.checkout_prepare_at)
                if self.now() < config.purchase_start:
                    checks = '商品、数量和地址（已开启无视价格）' if config.ignore_price else '商品、数量、地址和金额'
                    self.state(task_id, Status.PRECHECKING, '正在提前打开结算页（无需条件核对模式）；尚未提交' if config.skip_checks else f"正在提前核对结算{checks}；尚未提交")
                    try:
                        await adapter.prepare_checkout(config)
                        self.state(task_id, Status.SCHEDULED, '结算页已准备，条件未核对；等待设定时间提交' if config.skip_checks else "结算页核验已完成，等待实际抢购时间提交")
                        if self.now() > config.checkout_ready_by:
                            self.log(task_id, "准备完成晚于提前 10 秒的目标；将在有效抢购窗口内提交，不提前下单", "warning")
                    except NotReady as exc:
                        self.state(task_id, Status.SCHEDULED, f"提前准备尚未就绪：{exc}；到点继续检查解锁，不提前提交")
            await self.wait_for_start(config.purchase_start)
            until = config.purchase_end
            if fresh.sale_end and not config.skip_checks:
                until = min(until, datetime.fromisoformat(fresh.sale_end))
            monotonic_end = self.monotonic() + max(0, (until - self.now()).total_seconds())
            self.state(task_id, Status.RUNNING, '已到设定时间，直接执行页面下单；不核对结算条件' if config.skip_checks else "已到实际抢购开始时间，快速复核已准备结算；未解锁商品继续检查")
            attempt = 0
            while self.now() < until and self.monotonic() < monotonic_end:
                if not await self.wait_for_start(config.purchase_start, monotonic_end):
                    break
                if self.stop_event.is_set():
                    raise asyncio.CancelledError
                attempt += 1
                try:
                    checkout_started = self.monotonic()
                    checkout = await adapter.checkout(config)
                    checkout_ms = round((self.monotonic() - checkout_started) * 1000)
                    if not config.skip_checks and (checkout.sku != config.product.sku or checkout.quantity != config.quantity):
                        raise NeedsHuman("结算商品或数量不符")
                    if not config.price_allowed(checkout.total_cents):
                        raise NeedsHuman("结算金额超过上限或无法确认")
                    if self.stop_event.is_set():
                        raise asyncio.CancelledError
                    if self.now() < config.purchase_start:
                        raise NeedsHuman("电脑时间发生回调，尚未到实际抢购开始时间，未提交订单")
                    if self.now() >= until or self.monotonic() >= monotonic_end:
                        raise NeedsHuman("结算耗时超过本场次尝试窗口，未执行提交")
                    # Durable intent MUST be written before clicking. Even if
                    # the process dies at the next instruction, recovery only
                    # verifies and never blindly submits again.
                    checks = '无需条件核对模式：条件未核对' if config.skip_checks else '商品、数量和地址已核对；无视价格下单已开启' if config.ignore_price else '商品、数量、地址和金额已核对'
                    self.state(task_id, Status.SUBMITTING, f"{checks}（本次结算检查 {checkout_ms} 毫秒），正在提交一次订单",
                               submit_intent=uuid.uuid4().hex, submitted_at=self.now().isoformat())
                    submit_started = self.monotonic()
                    try:
                        await adapter.submit(config)
                    except Exception:
                        self.log(task_id, "提交响应不明确，先核验订单", "warning")
                    submit_ms = round((self.monotonic() - submit_started) * 1000)
                    submit_note = '页面操作耗时' if config.skip_checks else '含提交前复核'
                    self.state(task_id, Status.PAYMENT, f"提交动作结束（{submit_note} {submit_ms} 毫秒），正在确认付款界面；未确认前不报告抢购成功")
                    try:
                        order_id = await adapter.enter_payment(config)
                        self.store.update(task_id, payment_entered_at=self.now().isoformat(), payment_order_id=order_id)
                        self.state(task_id, Status.LOCKING, "已进入付款界面，正在锁单；退出支付并保留订单")
                        try:
                            await adapter.lock_order(config)
                        except Exception:
                            self.log(task_id, "付款界面已确认，但退出支付状态需人工核对；继续查询订单号", "warning")
                    except Exception:
                        self.log(task_id, "未能确认付款界面，查询是否已创建订单；不会重复提交", "warning")
                    self.state(task_id, Status.VERIFYING, '正在读取本次页面提交产生的订单号；不进行商品、地址或金额复核' if config.skip_checks else "正在查看订单号并核对商品、数量、金额和待付款状态")
                    result = await adapter.verify(config, baseline, since=datetime.fromisoformat(self.store.get(task_id)["submitted_at"]))
                    self.finish(task_id, result)
                    return
                except NotReady as exc:
                    self.log(task_id, f"第 {attempt} 次检查：{exc}")
                    await self.delay(min(self.retry_interval(config), max(0.001, (until - self.now()).total_seconds()), max(0.001, monotonic_end - self.monotonic())))
            self.state(task_id, Status.FAILED, "本场次尝试窗口结束，未提交订单")
        except asyncio.CancelledError:
            status = Status.WAITING if self.store.get(task_id)["submit_intent"] else Status.STOPPED
            self.state(task_id, status, "已停止后续购买，请核对本次订单" if status == Status.WAITING else "任务已停止，未提交订单")
        except NeedsHuman as exc:
            shot = await adapter.screenshot(task_id)
            self.state(task_id, Status.WAITING, str(exc), screenshot=shot)
        except Exception:
            # Avoid putting URLs, account details or cookies from raw exception
            # strings into the event stream.
            shot = await adapter.screenshot(task_id)
            self.state(task_id, Status.WAITING, "页面操作或网络请求失败，请检查应用浏览器并恢复", screenshot=shot)
        finally:
            if hasattr(adapter, 'aclose'):
                await adapter.aclose()

    def finish(self, task_id, result: OrderResult):
        stored = self.store.get(task_id)
        config = TaskConfig.model_validate(stored["config"])
        if stored.get("payment_entered_at"):
            result = result.model_copy(update={"payment_entered": True})
        if result.outcome == "created" and stored.get("payment_order_id") and result.order_id != stored["payment_order_id"]:
            result = OrderResult(outcome="unknown", message="付款界面订单号与订单列表不一致，请人工核对")
        if result.outcome == 'created' and stored.get('submission_order_id') and result.order_id != stored['submission_order_id']:
            result = OrderResult(outcome='unknown', order_id=stored['submission_order_id'], message='提交 API 订单号与订单列表不一致，请人工核对；不会重复提交')
        if result.outcome == "created" and (not result.order_id or (not config.skip_checks and result.sku != config.product.sku)
                or not config.price_allowed(result.total_cents)):
            result = OrderResult(outcome="unknown", message="缺少明确订单号、匹配商品或金额证据，请人工核对")
        if result.outcome == "created" and result.payment_entered:
            suffix = "；支付退出状态需人工核对" if result.payment_flow == "not_confirmed" else ""
            if config.skip_checks:
                suffix += '；无需条件核对模式，商品、数量、地址及金额未核对'
            payable = f'待付款 ¥{result.total_cents / 100:.2f}' if result.total_cents is not None else '待付款，金额以京东订单为准'
            result = result.model_copy(update={"message": f"抢购成功，锁单成功！订单号：{result.order_id}，{payable}" + suffix})
            status = Status.SUCCEEDED
        elif result.outcome == "created":
            result = result.model_copy(update={"message": f"已创建订单 {result.order_id}，但未确认进入付款界面，请人工核对；不会再次提交"})
            status = Status.WAITING
        else:
            status = Status.WAITING if result.outcome == "unknown" else Status.FAILED
        self.state(task_id, status, result.message, result=result.model_dump())

    async def reset(self, task_id):
        if self.busy:
            raise ValueError("请先停止任务或等待订单核验完成")
        task = self.store.get(task_id)
        if task is None:
            raise ValueError("任务不存在")
        if task.get('submission_order_id') or task['status'] in ACTIVE or task['status'] == Status.SUCCEEDED or (
                task['result'] and (task['result'].get('order_id') or task['result']['outcome'] == 'created')):
            raise ValueError("运行中或已有明确订单的任务不能重置")

        async def check_and_reset():
            # Reserve the same serial worker as purchases, so start/resume,
            # delete and concurrent reset cannot race the read-only check.
            adapter = self.adapter_factory()
            await adapter.baseline(TaskConfig.model_validate(task['config']))
            updated = self.store.reset(task_id)
            self.emit({'type': 'task', 'task': updated})
            self.emit({'type': 'log', 'event': self.store.events(task_id)[-1]})
            return updated

        self.task_id = task_id
        self.job = asyncio.create_task(check_and_reset())
        return await self.job

    async def stop(self, task_id):
        if not self.busy or self.task_id != task_id:
            return self.store.get(task_id)
        self.stop_event.set()
        task = self.store.get(task_id)
        if task["submit_intent"]:
            self.log(task_id, "已停止后续购买动作；正在完成本次订单核验", "warning")
        else:
            self.job.cancel()
            try:
                await self.job
            except asyncio.CancelledError:
                pass
            if self.store.get(task_id)["status"] in {Status.PREPARING, Status.RESERVING, Status.CART, Status.PRECHECKING, Status.SCHEDULED, Status.RUNNING}:
                self.state(task_id, Status.STOPPED, "任务已停止，未提交订单")
        return self.store.get(task_id)

    async def close(self):
        if self.busy:
            self.job.cancel()
            try:
                await self.job
            except asyncio.CancelledError:
                pass
