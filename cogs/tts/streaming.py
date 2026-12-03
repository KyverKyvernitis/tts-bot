"""Shared synthesis jobs for voice playback, prefetch and file attachments."""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import math
import os
import struct
import time
from dataclasses import replace

from .first_audio import enabled_for, segmented_cache_key, segments_for
from .runtime import MemoryBudget, PathLeases, ReplayBuffer, StreamJob, await_physical_completion, cancel_task_once
from .fluxo_rust import FalhaFilaRust, criar_fila_streaming, rust_habilitado
from .uso_para_anuncios import registrar_uso_tts


_PIPER_WAV_HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")


def _piper_stream_rate(prefix: bytes) -> int:
    """Validate the worker's PCM stream before giving its sample rate to the live decoder."""
    riff, size, wave, fmt, fmt_size, encoding, channels, rate, byte_rate, align, bits, data, length = (
        _PIPER_WAV_HEADER.unpack_from(prefix)
    )
    if ((riff, wave, fmt, data) != (b"RIFF", b"WAVE", b"fmt ", b"data")
            or (size, length) != (0xFFFFFFFF, 0xFFFFFFFF)
            or (fmt_size, encoding, channels, align, bits) != (16, 1, 1, 2, 16)
            or not 8000 <= rate <= 96000 or byte_rate != rate * 2):
        raise ValueError("formato WAV progressivo incompatível com o protocolo Piper")
    return rate


async def _iter_with_deadline(stream, deadline: float):
    """Itera um async iterator respeitando um prazo total no Python 3.10+.

    asyncio.timeout() só existe a partir do Python 3.11. O updater pode
    construir o runtime com Python 3.10, então usamos wait_for() em cada
    __anext__ mantendo o mesmo deadline global.
    """
    iterator = stream.__aiter__()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            try:
                message = await asyncio.wait_for(iterator.__anext__(), timeout=max(.001, remaining))
            except StopAsyncIteration:
                return
            yield message
    finally:
        close = getattr(iterator, "aclose", None)
        if callable(close):
            with contextlib.suppress(BaseException):
                await close()


class SharedSynthesisMixin:
    async def _produce_rust_provider_job(self, job: StreamJob, request: dict) -> None:
        from . import providers_rust
        provider_started = time.monotonic()
        stream = await providers_rust.start(request)
        try:
            if getattr(job.buffer, 'backend', '') == 'rust':
                async for _total, _count, _provider_ms in providers_rust.pump(stream, job.buffer):
                    if job.stop.is_set():
                        raise asyncio.CancelledError()
                    if not job.first_audio_ms:
                        job.first_audio_ms = max(0.0, (provider_started - job.started_at) * 1000.0 + _provider_ms)
                        job.network_first_audio_ms = max(0.0, job.first_audio_ms - job.slot_wait_ms)
                        self._record_latency_sample(f'{job.item.engine}_first_byte', job.first_audio_ms)
                        self._record_latency_sample(f'{job.item.engine}_network_first_byte', job.network_first_audio_ms)
            else:
                while True:
                    data = await stream.next_chunk()
                    if data is None:
                        break
                    if not await self._append_shared_audio(job, data):
                        raise asyncio.CancelledError()
            # Sample provider timings after EOF. This query cannot delay the
            # first PCM and the bounded fields contain no request content.
            metadata = getattr(stream, 'metadata', None)
            if callable(metadata):
                with contextlib.suppress(Exception):
                    startup = json.loads(await metadata()).get('startup') or {}
                    for stage in ('dns_ms', 'tcp_ms', 'proxy_ms', 'handshake_ms', 'headers_ms', 'first_body_ms', 'first_audio_ms'):
                        duration = startup.get(stage)
                        if type(duration) in (int, float) and math.isfinite(duration) and 0 <= duration <= 3_600_000:
                            self._record_latency_sample(f'{job.item.engine}_native_{stage}', duration)
        finally:
            stream.cancel()

    def _shared_synthesis_jobs(self) -> dict[str, StreamJob]:
        jobs = getattr(self, '_tts_shared_jobs', None)
        if jobs is None:
            jobs = self._tts_shared_jobs = {}
        return jobs

    def _audio_leases(self) -> PathLeases:
        leases = getattr(self, '_tts_path_leases', None)
        if leases is None:
            leases = self._tts_path_leases = PathLeases()
        return leases

    def _lease_audio_path(self, item, path: str) -> None:
        if not path or self._edge_stream_handle_for_path(path) is not None:
            return
        self._audio_leases().acquire(path, id(item))

    def _release_item_audio(self, item) -> None:
        if item is not None:
            self._audio_leases().release(id(item))

    def _acquire_shared_job(self, state, item, *, store_in_cache: bool) -> StreamJob:
        from . import audio as a
        key = self._cache_key(item)
        edge = item.engine == 'edge'
        vps_only = item.engine in {"edge", "gtts"} and enabled_for(item.guild_id, "route")
        forced_phone = edge and not vps_only and bool(getattr(item, '_edge_phone_recovery', False))
        segmented_key = segmented_cache_key(key) if not forced_phone and segments_for(item) else None
        if segmented_key is not None:
            key = segmented_key
        if vps_only:
            key += ':vps-startup'
        multi_edge = edge and bool(getattr(self, '_edge_sources_enabled', lambda: False)())
        source_bound = multi_edge and not forced_phone
        if source_bound:
            if not self._edge_select_source(item):
                raise RuntimeError('nenhuma origem Edge local disponível')
            # Completed audio remains reusable across origins in the audio
            # cache. An active producer, however, must keep its physical IP.
            key += ':edge-source:' + item._edge_source_ip
            if getattr(item, '_edge_source_probe', False):
                key += f':edge-source-probe:{id(item)}'
        if forced_phone:
            # A stalled VPS job can still have another consumer. Recovery must
            # start a phone job instead of attaching to that same failed origin.
            key += ':edge-phone'
        elif item.engine == 'edge' and getattr(item, '_edge_vps_probe', False):
            # A post-cooldown probe must contact the VPS itself, even if an old
            # worker job with identical text is still available for replay.
            key += f':edge-vps-probe:{id(item)}'
        elif item.engine == 'edge' and getattr(item, '_edge_vps_recovery', False):
            key += ':edge-vps'
        jobs = self._shared_synthesis_jobs()
        job = jobs.get(key)
        if job is None or job.stop.is_set() or job.buffer.closed:
            budget = getattr(self, '_tts_audio_memory_budget', None)
            if budget is None:
                limit = max(1024 * 1024, int(getattr(a.config, 'TTS_STREAM_MEMORY_BUDGET_BYTES', 16 * 1024 * 1024)))
                budget = self._tts_audio_memory_budget = MemoryBudget(limit)
            a._ensure_tts_temp_dirs()
            producer_item = item
            if multi_edge:
                # A consumer can retry another origin while this producer
                # still serves other consumers. Keep the phone recovery flags
                # isolated too: a local retry must not reclassify a phone job.
                producer_item = copy.copy(item)
                producer_item._edge_sources_attempted = set(getattr(item, '_edge_sources_attempted', ()) or ())
                if hasattr(item, '_edge_complete_file_retried'):
                    producer_item._edge_complete_file_retried = set(getattr(item, '_edge_complete_file_retried', ()) or ())
                if not source_bound:
                    # Phone streams have no local source lease or source IP.
                    # Inherited local history remains in the attempted set.
                    producer_item._edge_source_lease = None
                    producer_item._edge_source_reserved = False
                    producer_item._edge_source_ip = ''
                    producer_item._edge_source_probe = False
                    producer_item._edge_source_started = False
                    producer_item._edge_source_result_recorded = False
                    producer_item._edge_vps_probe = False
                    producer_item._edge_vps_recovery = False
            job = StreamJob(key=key, item=producer_item, started_at=time.monotonic(),
                actual_engine=item.engine, store_in_cache=store_in_cache, segmented_cache_key=segmented_key,
                buffer=ReplayBuffer(a._RUNTIME_DIR, budget,
                    memory_limit=a.TTS_EDGE_STREAM_CACHE_MEMORY_MAX_BYTES,
                    max_bytes=a.TTS_WORKER_AGENT_MAX_AUDIO_MB * 1024 * 1024))
            jobs[key] = job
            if source_bound:
                item._edge_source_lease = None
                item._edge_source_reserved = False
            if not bool(getattr(item, '_tts_prefetch', False)):
                job.foreground.set()
            job.task = asyncio.create_task(self._produce_shared_job(job))
            if source_bound:
                def release_cancelled_source(task):
                    if task.cancelled():
                        self._edge_source_release(job.item)
                job.task.add_done_callback(release_cancelled_source)
            elif item.engine == 'edge' and getattr(item, '_edge_vps_probe', False) and not getattr(item, '_edge_phone_recovery', False):
                def release_cancelled_probe(task):
                    if task.cancelled():
                        self._edge_rate_limit_policy().failed_other()
                job.task.add_done_callback(release_cancelled_probe)
        elif source_bound:
            # A shared job already owns its reservation. A joining consumer
            # must not retain a second lease or release the producer's probe.
            self._edge_source_release(item)
            self._edge_source_merge(item, job.item)
        job.references += 1
        job.store_in_cache = job.store_in_cache or store_in_cache
        if not bool(getattr(item, '_tts_prefetch', False)):
            job.foreground.set()
            self._get_synth_semaphore().promote(job.task)
            self._get_gtts_semaphore().promote(job.task)
        item._tts_shared_job = job
        return job

    def _release_shared_job(self, job: StreamJob) -> None:
        job.references = max(0, job.references - 1)
        if job.references:
            return
        if not job.buffer.ended and job.task is not None and not job.task.done():
            job.stop.set()
            cancel_task_once(job.task)
        self._close_shared_job_when_idle(job)

    def _close_shared_job_when_idle(self, job: StreamJob) -> None:
        if job.references or job.cleanup_scheduled:
            return
        pending = [task for task in (job.task, job.cache_task, *job.pending_io)
                   if task is not None and not task.done()]
        if pending:
            job.cleanup_scheduled = True
            def retry(_):
                job.cleanup_scheduled = False
                self._close_shared_job_when_idle(job)
            pending[-1].add_done_callback(retry)
            return
        if self._shared_synthesis_jobs().get(job.key) is job:
            self._shared_synthesis_jobs().pop(job.key, None)
        job.buffer.close()
        if job.path and not os.path.abspath(job.path).startswith(os.path.abspath(self._tts_cache_directory()) + os.sep):
            self._audio_leases().remove(job.path)

    async def _append_shared_audio(self, job: StreamJob, data: bytes) -> bool:
        if job.stop.is_set() or not data:
            return False
        task = asyncio.current_task()
        job.pending_io.add(task)
        received_at = time.monotonic()
        try:
            await job.buffer.append(data)
            if not job.first_audio_ms:
                job.first_audio_ms = (received_at - job.started_at) * 1000.0
                job.network_first_audio_ms = max(0.0, job.first_audio_ms - job.slot_wait_ms)
                self._record_latency_sample(f'{job.item.engine}_first_byte', job.first_audio_ms)
                self._record_latency_sample(f'{job.item.engine}_network_first_byte', job.network_first_audio_ms)
            return not job.stop.is_set()
        finally:
            job.pending_io.discard(task)

    async def _shared_prefetch_slot(self, job: StreamJob):
        if job.foreground.is_set():
            return None
        if job.item.engine == 'edge':
            semaphore = self._get_edge_prefetch_semaphore()
        elif job.item.engine == 'gtts':
            semaphore = self._get_gtts_prefetch_semaphore()
        else:
            return None
        if semaphore is None:
            # With one physical gTTS worker, speculative work must not occupy
            # the only slot before its queued speech becomes foreground.
            await job.foreground.wait()
            return None
        waiter = asyncio.create_task(semaphore.acquire())
        promotion = asyncio.create_task(job.foreground.wait())
        transferred = False
        def return_grant(future):
            if not future.cancelled() and future.exception() is None and future.result():
                semaphore.release()
        try:
            await asyncio.wait({waiter, promotion}, return_when=asyncio.FIRST_COMPLETED)
            if not job.foreground.is_set() and waiter.done() and not waiter.cancelled():
                transferred = bool(waiter.result())
                return semaphore if transferred else None
            return None
        finally:
            promotion.cancel()
            if not transferred:
                if waiter.done():
                    return_grant(waiter)
                else:
                    waiter.add_done_callback(return_grant)
                    waiter.cancel()

    async def _produce_piper_stream_job(self, job: StreamJob) -> None:
        """Piper is phone-only; never attempt VPS or substitute another engine."""
        from . import audio as a
        semaphore = getattr(self, "_piper_stream_slots", None)
        if semaphore is None:
            semaphore = self._piper_stream_slots = asyncio.Semaphore(1)
        started = time.monotonic()
        acquired = False
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=a.TTS_PIPER_WORKER_TIMEOUT_SECONDS)
            acquired = True
            job.slot_wait_ms = (time.monotonic() - started) * 1000
            job.deadline = time.monotonic() + a.TTS_PIPER_WORKER_TIMEOUT_SECONDS
            job.slot_ready.set()
            job.route = "worker"
            await self._produce_worker_stream_job(job)
            if job.buffer.size <= 44:
                raise RuntimeError("Piper retornou WAV vazio")
            await job.buffer.finish()
            duration = (time.monotonic() - job.started_at) * 1000.0
            self._record_engine_success("piper", duration, route="worker")
            self._record_route_engine_result("piper", "worker", duration)
            if not getattr(job.item, "_tts_worker_cache_hit", False):
                registrar_uso_tts(getattr(self, "bot", None), job.item, sintetizado=True)
            self._schedule_persistent_synt_success(job.item.guild_id, "piper")
            metrics = self._get_metrics_store()
            metrics["piper_stream_completed"] = int(metrics.get("piper_stream_completed", 0)) + 1
            metrics["piper_stream_audio_bytes"] = int(metrics.get("piper_stream_audio_bytes", 0)) + job.buffer.size
            if job.store_in_cache:
                job.cache_task = self._schedule_tts_background(self._materialize_shared_job(job, cache=True))
                for handle in self._get_edge_stream_handles().values():
                    if handle.shared_job is job:
                        handle.cache_task = job.cache_task
        except asyncio.CancelledError as error:
            job.stop.set()
            await job.buffer.finish(error)
            raise
        except Exception as error:
            job.stop.set()
            await job.buffer.finish(error)
            metrics = self._get_metrics_store()
            metrics["piper_stream_failures"] = int(metrics.get("piper_stream_failures", 0)) + 1
            self._record_engine_failure("piper", error, duration_ms=(time.monotonic() - started) * 1000, item=job.item, route="worker")
        finally:
            job.piper_format_ready.set()
            job.slot_ready.set()
            if acquired:
                semaphore.release()

    async def _produce_shared_job(self, job: StreamJob) -> None:
        from . import audio as a
        if job.item.engine == "piper":
            return await self._produce_piper_stream_job(job)
        vps_only = enabled_for(job.item.guild_id, "route") or job.segmented_cache_key is not None
        forced_phone = not vps_only and bool(getattr(job.item, '_edge_phone_recovery', False))
        forced_vps = vps_only or bool(getattr(job.item, '_edge_vps_recovery', False) or getattr(job.item, '_edge_vps_probe', False))
        if forced_phone:
            semaphore = getattr(self, '_tts_edge_phone_stream_slots', None)
            if semaphore is None:
                semaphore = self._tts_edge_phone_stream_slots = asyncio.Semaphore(2)
        else:
            semaphore = self._get_synth_semaphore() if job.item.engine == 'edge' else self._get_gtts_semaphore()
        prefetch = None
        acquired = False
        blocking = None
        engine = job.item.engine
        unbound_endpoint = None
        unbound_endpoint_active = False
        source_bound = engine == 'edge' and not forced_phone and bool(getattr(self, '_edge_sources_enabled', lambda: False)())
        started = time.monotonic()
        # A decisão de geração é independente do health do Worker.
        prefer_worker, decision_reason = self._tts_agent_should_try_worker(job.item) if self._tts_agent_route_available() else (False, "worker_offline_or_not_ready")
        expected_worker = bool(forced_phone or (not forced_vps and not source_bound and prefer_worker and self._worker_stream_available_for(job.item)))
        self._observe_tts_route_decision(route="worker" if expected_worker else "vps", reason="vps_startup_canary" if vps_only else "phone_recovery" if forced_phone else "vps_recovery" if forced_vps else decision_reason)
        try:
            if forced_phone:
                # Reserve phone capacity separately: remote synthesis must not
                # block the local VPS Edge recovery probe.
                await asyncio.wait_for(semaphore.acquire(), timeout=0.15)
            else:
                prefetch = await self._shared_prefetch_slot(job)
                await semaphore.acquire(foreground=job.foreground.is_set())
            acquired = True
            if prefetch is not None and job.foreground.is_set():
                prefetch.release()
                prefetch = None
            job.slot_wait_ms = (time.monotonic() - started) * 1000.0
            job.deadline = time.monotonic() + (a.TTS_EDGE_STREAM_TOTAL_TIMEOUT_SECONDS if engine == 'edge' else a.TTS_GTTS_TIMEOUT_SECONDS)
            job.slot_ready.set()
            self._record_latency_sample(f'{engine}_slot_wait', job.slot_wait_ms)
            # Protocol v2 is selected only when explicitly advertised. The
            # provider remains local when an older worker is connected.
            worker_stream = getattr(self, '_produce_worker_stream_job', None)
            use_worker = callable(worker_stream) and (forced_phone or not forced_vps and not source_bound and self._worker_stream_available_for(job.item))
            if use_worker:
                try:
                    await worker_stream(job)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if forced_phone or job.buffer.size:
                        raise
                    job.route = 'local_fallback'
                    use_worker = False
            if not use_worker:
                from . import providers_rust
                if providers_rust.enabled():
                    request = dict(engine=engine, text=job.item.text,
                        timeout_seconds=max(.001, job.deadline - time.monotonic()),
                        max_audio_bytes=job.buffer.max_bytes)
                    if job.segmented_cache_key is not None:
                        request['startup_segments'] = True
                    if engine == 'edge':
                        job.item._edge_vps_attempted = True
                        request.update(voice=a.validate_voice(job.item.voice, getattr(self, 'edge_voice_names', set())),
                            rate=self._normalize_edge_rate(job.item.rate),
                            pitch=self._normalize_edge_pitch(job.item.pitch),
                            connect_timeout_seconds=a.TTS_EDGE_CONNECT_TIMEOUT_SECONDS,
                            receive_timeout_seconds=a.TTS_EDGE_RECEIVE_TIMEOUT_SECONDS)
                        if source_bound:
                            if not self._edge_select_source(job.item):
                                raise RuntimeError('nenhuma origem Edge local disponível')
                            lease = job.item._edge_source_lease
                            self._edge_source_pool().start(lease)
                            if not getattr(lease, 'endpoint_key', ''):
                                lease.endpoint_key = a.edge_endpoint_telemetry.choose(lease.source_ip)
                                a.edge_endpoint_telemetry.start(lease.endpoint_key, lease.source_ip)
                            attempted = set(getattr(job.item, '_edge_sources_attempted', ()) or ())
                            attempted.add(lease.source_ip)
                            job.item._edge_sources_attempted = attempted
                            job.item._edge_source_started = True
                            request.update(source_ip=lease.source_ip, endpoint=lease.endpoint_key)
                        else:
                            meter = getattr(a, 'edge_endpoint_telemetry', None)
                            if meter is not None:
                                unbound_endpoint = meter.choose()
                                meter.start(unbound_endpoint, '')
                                unbound_endpoint_active = True
                                request['endpoint'] = unbound_endpoint
                    else:
                        request.update(language=job.item.language or a.GTTS_DEFAULT_LANGUAGE,
                            tld=getattr(job.item, 'tld', 'com'))
                    await self._produce_rust_provider_job(job, request)
                elif engine == 'edge':
                    job.item._edge_vps_attempted = True
                    voice = a.validate_voice(job.item.voice, getattr(self, 'edge_voice_names', set()))
                    options = dict(text=job.item.text, voice=voice,
                        rate=self._normalize_edge_rate(job.item.rate), pitch=self._normalize_edge_pitch(job.item.pitch),
                        connect_timeout=a.TTS_EDGE_CONNECT_TIMEOUT_SECONDS,
                        receive_timeout=a.TTS_EDGE_RECEIVE_TIMEOUT_SECONDS)
                    async with contextlib.AsyncExitStack() as stack:
                        if source_bound:
                            communicate = await stack.enter_async_context(self._edge_source_communicate(job.item, **options))
                        else:
                            # Older extracted-method test harnesses intentionally
                            # omit the optional endpoint adapter; keep that
                            # fallback compatible with their minimal audio stub.
                            endpoint_meter = getattr(a, 'edge_endpoint_telemetry', None)
                            if endpoint_meter is not None:
                                unbound_endpoint = endpoint_meter.choose()
                                stack.enter_context(a.edge_endpoint_scope(unbound_endpoint))
                                endpoint_meter.start(unbound_endpoint, "")
                                unbound_endpoint_active = True
                            communicate = a.edge_tts.Communicate(**options)
                        async for message in _iter_with_deadline(communicate.stream(), job.deadline):
                            data = self._edge_stream_audio_chunk(message)
                            if data and not await self._append_shared_audio(job, data):
                                raise asyncio.CancelledError()
                else:
                    language = (job.item.language or a.GTTS_DEFAULT_LANGUAGE).lower().replace('_', '-')
                    if language == 'pt-br':
                        language = 'pt'
                    native = a.EdgeStreamHandle(fifo_path='', part_path='', cache_key=job.key,
                        state=self._get_state(job.item.guild_id), item=job.item,
                        queue=asyncio.Queue(), store_in_cache=False, started_at=job.started_at,
                        first_audio_ms=0.0, engine='gtts', shared_job=job,
                        stop_requested=job.stop)
                    loop = asyncio.get_running_loop()
                    blocking = loop.run_in_executor(self._get_gtts_executor(), self._gtts_stream_blocking,
                        native, loop, language, getattr(job.item, 'tld', 'com'))
                    try:
                        await asyncio.wait_for(asyncio.shield(blocking), timeout=max(.001, job.deadline - time.monotonic()))
                    except (asyncio.CancelledError, asyncio.TimeoutError):
                        job.stop.set()
                        # Consumers stop immediately; this producer owns its
                        # physical slot until the blocking request really ends.
                        with contextlib.suppress(Exception):
                            await await_physical_completion(blocking)
                        raise
            if job.buffer.size <= 0:
                raise RuntimeError('engine não enviou áudio')
            await job.buffer.finish()
            duration = (time.monotonic() - job.started_at) * 1000.0
            self._record_engine_success(engine, duration, route=job.route)
            cached = bool(job.route == 'worker' and getattr(job.item, '_tts_worker_cache_hit', False))
            actual_route = 'worker' if job.route == 'worker' else 'vps'
            self._record_route_engine_result(job.actual_engine if actual_route == 'worker' else engine, actual_route, duration, cached=cached)
            if not cached:
                registrar_uso_tts(getattr(self, "bot", None), job.item, sintetizado=True)
                self._observe_tts_effective_route(route=actual_route, reason='worker_fallback' if job.route == 'local_fallback' else decision_reason if actual_route == 'vps' else 'synth_ok')
            if source_bound and job.route != 'worker':
                self._edge_source_succeeded(job.item, duration, first_audio_ms=job.first_audio_ms)
            elif unbound_endpoint_active:
                a.edge_endpoint_telemetry.success(unbound_endpoint, "", duration, job.first_audio_ms)
                unbound_endpoint_active = False
            self._record_latency_sample(f'synthesis:{engine}:{job.route}', duration - job.slot_wait_ms)
            cached = bool(getattr(job.item, '_tts_worker_cache_hit', False))
            history = self._route_measurements()
            history.record(engine, job.item.text, job.route, 'first_audio', job.first_audio_ms, cached=cached)
            history.record(engine, job.item.text, job.route, 'total', duration, cached=cached)
            self._schedule_persistent_synt_success(job.item.guild_id, engine)
            metrics = self._get_metrics_store()
            metrics[f'{engine}_stream_completed'] = int(metrics.get(f'{engine}_stream_completed', 0)) + 1
            metrics[f'{engine}_stream_audio_bytes'] = int(metrics.get(f'{engine}_stream_audio_bytes', 0)) + job.buffer.size
            if job.store_in_cache:
                job.cache_task = self._schedule_tts_background(self._materialize_shared_job(job, cache=True))
                for handle in self._get_edge_stream_handles().values():
                    if handle.shared_job is job:
                        handle.cache_task = job.cache_task
        except asyncio.CancelledError as error:
            if unbound_endpoint_active:
                a.edge_endpoint_telemetry.cancel(unbound_endpoint, "")
                unbound_endpoint_active = False
            job.stop.set()
            await job.buffer.finish(error)
            raise
        except Exception as error:
            if unbound_endpoint_active:
                a.edge_endpoint_telemetry.failure(unbound_endpoint, "", error)
                unbound_endpoint_active = False
            job.stop.set()
            await job.buffer.finish(error)
            # A remote Edge failure must not trip the VPS's local circuit breaker.
            if not (engine == 'edge' and job.route == 'worker'):
                self._record_engine_failure(engine, error, duration_ms=(time.monotonic() - started) * 1000, item=job.item, route=job.route)
                # O producer já registrou a falha da tentativa remota.
                if job.route != 'worker':
                    self._record_route_engine_result(engine, 'vps', (time.monotonic() - started) * 1000, error=error)
            metrics = self._get_metrics_store()
            metrics[f'{engine}_stream_failures'] = int(metrics.get(f'{engine}_stream_failures', 0)) + 1
        finally:
            if source_bound:
                self._edge_source_release(job.item)
            job.slot_ready.set()
            if acquired:
                semaphore.release()
            if prefetch is not None:
                prefetch.release()

    async def _materialize_shared_job(self, job: StreamJob, *, cache: bool) -> str:
        if job.path and os.path.isfile(job.path):
            return job.path
        path = self._make_runtime_temp_file(suffix='.wav' if job.item.engine == 'piper' else '.mp3')
        try:
            await job.buffer.copy_to(path)
            if job.item.engine == 'piper':
                size = os.path.getsize(path)
                if size <= 44 or size >= 0xFFFFFFFF:
                    raise RuntimeError('WAV progressivo Piper inválido')
                with open(path, 'r+b') as audio:
                    if audio.read(4) != b'RIFF':
                        raise RuntimeError('cabeçalho Piper inválido')
                    audio.seek(4)
                    audio.write(struct.pack('<I', size - 8))
                    audio.seek(40)
                    audio.write(struct.pack('<I', size - 44))
            if cache:
                item = replace(job.item, engine=job.actual_engine, _cache_key_value=job.segmented_cache_key, _dedup_signature=None)
                path = await self._store_in_cache(self._get_state(item.guild_id), item, path)
                if job.item.engine != 'piper' and job.segmented_cache_key is None and not enabled_for(item.guild_id, "route"):
                    self._schedule_worker_turbo_cache_store(item, path)
            job.path = path
            for handle in self._get_edge_stream_handles().values():
                if handle.shared_job is job:
                    handle.cache_path = path
            return path
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(path)
            raise

    async def _shared_job_file(self, state, item, *, store_in_cache: bool) -> tuple[str, bool]:
        job = self._acquire_shared_job(state, item, store_in_cache=store_in_cache)
        try:
            await asyncio.shield(job.task)
            if job.buffer.error is not None:
                raise job.buffer.error
            if job.cache_task is None:
                job.cache_task = asyncio.create_task(self._materialize_shared_job(job, cache=store_in_cache))
            path = await asyncio.shield(job.cache_task)
            self._lease_audio_path(item, path)
            item._tts_actual_engine = job.actual_engine
            item._tts_audio_origin = 'generated'
            item._tts_audio_route = job.route
            return path, not os.path.abspath(path).startswith(os.path.abspath(self._tts_cache_directory()) + os.sep)
        finally:
            if item.engine == 'edge':
                if bool(getattr(self, '_edge_sources_enabled', lambda: False)()):
                    self._edge_source_merge(item, job.item)
                for flag in ('_edge_worker_attempted', '_edge_vps_attempted'):
                    if getattr(job.item, flag, False):
                        setattr(item, flag, True)
            self._release_shared_job(job)

    def _tts_cache_directory(self) -> str:
        from . import audio as a
        return a._CACHE_DIR

    async def _shared_stream_reader(self, handle) -> None:
        job = handle.shared_job
        try:
            async for chunk in job.buffer.chunks():
                if handle.consumer_abandoned:
                    return
                await self._edge_stream_enqueue(handle, chunk)
                handle.audio_bytes += len(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            handle.error = error
            if isinstance(error, FalhaFilaRust):
                metricas = self._get_metrics_store()
                nome = "tts_fluxo_rust_falhas_em_reproducao"
                metricas[nome] = int(metricas.get(nome, 0)) + 1
        finally:
            if handle.item.engine == 'edge' and bool(getattr(self, '_edge_sources_enabled', lambda: False)()):
                self._edge_source_merge(handle.item, job.item)
            with contextlib.suppress(asyncio.CancelledError):
                await self._signal_stream_end(handle)

    async def _prepare_shared_stream(self, state, item, *, store_in_cache: bool):
        from . import audio as a
        consumer_started = time.monotonic()
        job = self._acquire_shared_job(state, item, store_in_cache=store_in_cache)
        handle = None
        try:
            await job.slot_ready.wait()
            slot_ready_at = time.monotonic()
            consumer_slot_wait = (slot_ready_at - consumer_started) * 1000
            if job.buffer.error is not None:
                raise job.buffer.error
            edge = item.engine == 'edge'
            prebuffer, profile = self._edge_prebuffer_ms(item) if edge else (0, '')
            minimum = max(1024, prebuffer * 6) if edge else 1
            timeout = (a.TTS_PIPER_WORKER_TIMEOUT_SECONDS if item.engine == 'piper'
                       else a.TTS_EDGE_STREAM_FIRST_AUDIO_TIMEOUT_SECONDS if edge
                       else a.TTS_GTTS_STREAM_FIRST_AUDIO_TIMEOUT_SECONDS)
            if edge and getattr(item, '_edge_phone_recovery', False):
                timeout = min(timeout, a.TTS_EDGE_PHONE_FIRST_AUDIO_TIMEOUT_SECONDS)
            if item.engine == 'piper':
                # Prime FFmpeg while the phone synthesizes the first sentence.
                await asyncio.wait_for(job.piper_format_ready.wait(), timeout=timeout)
                if job.buffer.error is not None:
                    raise job.buffer.error
                minimum = _PIPER_WAV_HEADER.size + 2
            # Só a fila entre ReplayBuffer e FIFO tem um consumidor.
            # ReplayBuffer permanece em Python para cache e múltiplos leitores.
            fila, mecanismo_fila = criar_fila_streaming(
                maximo_blocos=a.TTS_EDGE_STREAM_QUEUE_MAX_CHUNKS,
                bytes_por_bloco=a.TTS_EDGE_STREAM_CHUNK_BYTES,
                sentinela=a._TTS_STREAM_END,
            )
            path = self._make_edge_stream_fifo()
            handle = a.EdgeStreamHandle(fifo_path=path, part_path='', cache_key=job.key,
                state=state, item=item, queue=fila, mecanismo_fila=mecanismo_fila,
                store_in_cache=False, started_at=consumer_started, first_audio_ms=job.first_audio_ms,
                engine=item.engine, shared_job=job, prebuffer_ms=prebuffer,
                prebuffer_profile_key=profile, synth_slot_wait_ms=consumer_slot_wait,
                network_first_audio_ms=job.network_first_audio_ms,
                cache_task=job.cache_task, cache_path=job.path)
            self._get_edge_stream_handles()[os.path.abspath(path)] = handle
            metricas = self._get_metrics_store()
            nome = f"tts_fluxo_{mecanismo_fila}_streams"
            metricas[nome] = int(metricas.get(nome, 0)) + 1
            if mecanismo_fila == "python" and rust_habilitado():
                nome = "tts_fluxo_rust_fallbacks_inicializacao"
                metricas[nome] = int(metricas.get(nome, 0)) + 1
            from . import source_rust
            if source_rust.uses_native_source(handle):
                # Rust reads replay directly into FFmpeg. No compressed audio
                # crosses back through Python's FIFO queue in this route.
                handle.producer_task = None
                handle.mecanismo_fila = 'rust_source'
            else:
                handle.producer_task = asyncio.create_task(self._shared_stream_reader(handle))
            early_count = int(getattr(self, '_tts_early_decoders', 0))
            if (a.TTS_FFMPEG_PRIME_ENABLED and getattr(a.config, 'TTS_FFMPEG_OVERLAP_ENABLED', True)
                    and not getattr(item, '_tts_prefetch', False)
                    and not self._is_music_active_for_guild(item.guild_id)
                    and early_count < max(1, int(getattr(a.config, 'TTS_FFMPEG_OVERLAP_CONCURRENCY', 2)))):
                self._tts_early_decoders = early_count + 1
                handle._early_counted = True
                handle._early_started = time.monotonic()
                await self._activate_edge_stream(handle)
                handle._early_source, handle._early_kind = self._make_discord_tts_source_for_item(path, item)
                handle._early_read = asyncio.create_task(asyncio.to_thread(handle._early_source.read))
            if item.engine == 'piper':
                timeout = max(.001, job.deadline - time.monotonic())
            await asyncio.wait_for(job.buffer.wait_for_bytes(minimum), timeout=timeout)
            ready_at = time.monotonic()
            handle.first_audio_ms = (ready_at - consumer_started) * 1000
            handle.network_first_audio_ms = max(0, handle.first_audio_ms - consumer_slot_wait)
            handle.first_audio_ready.set()
            item._tts_actual_engine = job.actual_engine
            item._tts_audio_origin = 'progressive'
            item._tts_audio_route = job.route
            metrics = self._get_metrics_store()
            metrics[f'{item.engine}_stream_started'] = int(metrics.get(f'{item.engine}_stream_started', 0)) + 1
            self._record_average_metric(f'{item.engine}_stream_first_audio_total_ms',
                f'{item.engine}_stream_first_audio_samples', handle.first_audio_ms)
            self._record_latency_sample(f'{item.engine}_first_audio', handle.first_audio_ms)
            first_byte_at = job.started_at + job.first_audio_ms / 1000.0
            self._record_latency_sample(f'{item.engine}_prebuffer_wait',
                max(0.0, (ready_at - max(slot_ready_at, first_byte_at)) * 1000.0))
            if edge and bool(getattr(self, '_edge_sources_enabled', lambda: False)()):
                self._edge_source_merge(item, job.item)
            return handle
        except BaseException:
            if item.engine == 'edge':
                if bool(getattr(self, '_edge_sources_enabled', lambda: False)()):
                    self._edge_source_merge(item, job.item)
                for flag in ('_edge_worker_attempted', '_edge_vps_attempted'):
                    if getattr(job.item, flag, False):
                        setattr(item, flag, True)
            if handle is not None:
                await self._finalize_edge_stream(handle, cancel=True)
            else:
                self._release_shared_job(job)
            raise

    def _shutdown_shared_synthesis(self) -> None:
        for job in list(self._shared_synthesis_jobs().values()):
            job.references = 0
            self._release_shared_job(job)


    async def _produce_worker_stream_job(self, job):
        from . import audio as a
        base = self._phone_worker_tts_base_url()
        piper = job.item.engine == 'piper'
        if piper:
            payload = {
                'text': job.item.text,
                'model_name': a.TTS_PIPER_MODEL_NAME,
                'early_wav_header': True,
                'speed': str(getattr(job.item, 'piper_speed', '1.0')),
                'pitch_semitones': str(getattr(job.item, 'piper_pitch', '0')),
                'timeout_seconds': max(2.0, job.deadline - time.monotonic()),
                'max_audio_bytes': job.buffer.max_bytes,
            }
        else:
            payload = self._tts_agent_payload_for_item(job.item)
            payload['preferred_engine'] = job.item.engine
        headers = {'Authorization': f'Bearer {a.PHONE_WORKER_TOKEN}', 'Accept': 'audio/wav' if piper else 'audio/mpeg'}
        duration = a.TTS_PIPER_WORKER_TIMEOUT_SECONDS if piper else a.TTS_WORKER_AGENT_SYNTH_TIMEOUT_SECONDS
        timeout = a.aiohttp.ClientTimeout(
            total=min(duration, max(.001, job.deadline - time.monotonic())),
            sock_connect=min(4, duration),
            # Se o processo residente parar de produzir blocos, encerra o
            # stream em tempo limitado. A recuperação WAV usa o mesmo Piper.
            **({'sock_read': float(getattr(a, 'TTS_PIPER_STREAM_IDLE_TIMEOUT_SECONDS', 15.0))}
               if piper else {}),
        )
        session = await self._get_phone_worker_http_session()
        started = time.monotonic()
        metrics = self._get_metrics_store()
        metrics['tts_agent_synth_attempts'] = int(metrics.get('tts_agent_synth_attempts', 0)) + 1
        job.route = 'worker'
        if job.item.engine == 'edge':
            job.item._edge_worker_attempted = True
        try:
            async with session.post(f'{base}/piper/synthesize.stream' if piper else f'{base}/tts-agent/synthesize.stream', headers=headers, json=payload, timeout=timeout) as response:
                if response.status != 200:
                    if response.status in {404, 405}:
                        self._tts_agent_route_state()['stream_protocol'] = 0
                    detail = await response.content.read(200)
                    raise RuntimeError(f'worker stream HTTP {response.status}: {detail!r}')
                if response.headers.get('X-Core-Worker-Stream-Protocol') != '2':
                    raise RuntimeError('worker não confirmou protocolo progressivo')
                engine = self._worker_header_value(response.headers, 'X-Core-Worker-Engine')
                if engine != job.item.engine or self._worker_header_value(response.headers, 'X-Core-Worker-Audio-Format') != ('wav' if piper else 'mp3'):
                    raise RuntimeError('metadados incompatíveis no stream do worker')
                job.actual_engine = engine
                job.item._tts_worker_cache_hit = self._worker_header_value(response.headers, 'X-Core-Worker-Cache-Hit') == 'true'
                prefix = bytearray() if piper else None
                async for chunk in response.content.iter_chunked(16384):
                    if prefix is not None:
                        prefix.extend(chunk)
                        if not job.piper_pcm_rate and len(prefix) >= _PIPER_WAV_HEADER.size:
                            job.piper_pcm_rate = _piper_stream_rate(prefix)
                            job.piper_format_ready.set()
                        if len(prefix) < _PIPER_WAV_HEADER.size + 2:
                            continue
                        chunk = bytes(prefix)
                        prefix = None
                    if not await self._append_shared_audio(job, chunk):
                        raise asyncio.CancelledError()
                if piper and (prefix is not None or job.buffer.size % 2):
                    raise RuntimeError('PCM Piper truncado')
                if not job.buffer.size:
                    raise RuntimeError('worker stream vazio')
                self._record_tts_agent_synth_success(total_ms=(time.monotonic() - started) * 1000,
                    data={'requested_engine': job.item.engine, 'selected_engine': engine,
                          'audio_format': 'wav' if piper else 'mp3', 'audio_bytes_len': job.buffer.size,
                          'cache_hit': job.item._tts_worker_cache_hit,
                          'worker_id': self._worker_header_value(response.headers, 'X-Core-Worker-Id'),
                          'worker_version': self._worker_header_value(response.headers, 'X-Core-Worker-Version')})
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._record_route_engine_result(job.actual_engine, 'worker', (time.monotonic() - started) * 1000, error=error)
            if job.item.engine == 'edge' and not getattr(job.item, '_edge_phone_recovery', False):
                self._record_edge_phone_failure(error)
            if not getattr(job.item, '_edge_phone_recovery', False) and not (
                job.item.engine == 'edge' and a.re.search(r"(?<!\d)429(?!\d)", str(error))
            ):
                self._mark_tts_agent_synth_failure(error)
            raise
