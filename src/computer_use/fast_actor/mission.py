"""Optional mission supervision. Only the operator owns the input lease."""
from __future__ import annotations

import base64
from collections import deque
from hashlib import sha256
import json
from pathlib import Path
from threading import Thread
from time import monotonic, time_ns
from uuid import uuid4

from src.config_loader import ConfigLoader
from src.local_model_bindings import runtime_profile_fields
from src.node_storage.profile_storage import get_profile, profile_category_dir, read_profile_document, AGENT_PROFILE_DIR
from src.runtime_cancellation import CancellationRequested, CancellationSignal, combine_cancel_sources, raise_if_cancel_requested
from ..contracts import ComputerUseError
from .learning.archive import write_record
from .mission_brief import Brief, Report
from .mission_navigation import ObjectiveHistory, ROUTE_INSTRUCTIONS, prior_navigation, save_objective
from .mission_replay import playback, replay_samples
from .model_routing import Endpoint, auxiliary
from .vision_response import classify_transport_failure


def director_catalog():
    """Expose profile references only, never prompts, secrets or provider configuration."""
    rows = []
    for profile in read_profile_document(profile_category_dir(AGENT_PROFILE_DIR))['profiles']:
        if profile['node_type_id'] != 'agent_node':
            continue
        fields = profile['fields']
        if 'system_tools' not in fields.get('tools', []) or not fields.get('system_prompt'):
            continue
        local = runtime_profile_fields(profile)
        provider = local.get('provider_id', '')
        config = ConfigLoader().get_provider_config(provider) if provider else None
        rows.append(dict(id=profile['id'], name=profile['name'], provider_id=provider,
                         model=local.get('model') or (config or {}).get('model', ''),
                         web_search=local.get('web_search', 'disabled'), tools=local.get('tools', [])))
    return rows


def expert(settings, agent, actor):
    profile = get_profile(profile_category_dir(AGENT_PROFILE_DIR), settings.director_profile)
    if profile is None or profile['node_type_id'] != 'agent_node':
        raise ComputerUseError('Select an installed AgentPark agent profile for the mission director.')
    fields = runtime_profile_fields(profile)
    if 'system_tools' not in fields.get('tools', []) or not fields.get('system_prompt'):
        raise ComputerUseError('Mission director requires system_tools and a system prompt.')
    if settings.director.source == 'auto':
        provider = fields.get('provider_id')
        if not provider:
            raise ComputerUseError('Configure the director expert model in this project.')
        config = ConfigLoader().get_provider_config(provider)
        if not config:
            raise ComputerUseError('Mission director provider unavailable: '+provider)
        model = fields.get('model') or config.get('model')
        if not model:
            raise ComputerUseError('Missing director model.')
        endpoint = Endpoint(provider, model, settings.director.reasoning_effort or
                            fields.get('reasoning_effort') or config.get('reasoningEffort') or '', config)
    else:
        endpoint = auxiliary(settings.director, agent, actor)
    return endpoint, fields['system_prompt']+'\n'+fields.get('instruction','')


class MissionDirector:
    def __init__(self, settings, endpoint, instructions, build_agent, goal, root: Path, application: str, cancel):
        self.settings, self.endpoint, self.instructions = settings, endpoint, instructions
        self.goal, self.cancel = goal, cancel
        identity = json.dumps([application, goal, settings.director_profile], ensure_ascii=False)
        self.folder = root/'missions'/sha256(identity.encode()).hexdigest()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.history = deque(maxlen=settings.memory_depth)
        self.retrospectives = deque(maxlen=settings.memory_depth)
        self.maps = None
        self.objectives = ObjectiveHistory()
        restored = False
        for path in sorted(self.folder.glob('*.json'), reverse=True):
            report = Report.model_validate_json(path.read_bytes())
            if len(self.history) < self.history.maxlen:
                self.history.appendleft(report)
            if report.phase == 'replay' and len(self.retrospectives) < self.retrospectives.maxlen:
                self.retrospectives.appendleft(report)
            if not restored and report.brief.objective:
                restored = self.objectives.restore(path, report)
            if restored and len(self.retrospectives) == self.retrospectives.maxlen:
                break
        self.run_id = uuid4().hex
        self.activity = None
        self.factory = build_agent(self.folder/self.run_id)
        self.reports = []
        self.started = monotonic()
        self.worker = None
        self.error = None
        self.interruptions = []
        self.interrupted = None
        self.review_failure = None
        self.latest = None
        self.next_at = 0.
        self.clock = 0
        self.index = 0
        self.recent = deque(maxlen=settings.replay_frames)
        self.checkpoints = []
        self.delivered = None
        self.feedback = None
        self.stop = CancellationSignal()
        self.scene_observer = None

    def assignment(self, role, report=None):
        if report is None and not self.history:
            return ''
        if report is None:
            report = self.history[-1]
        brief = report.brief
        if brief.action == 'pause':
            return ''
        return (
            '\nDirector checkpoint. Reconcile with the current view. Never change goal or permissions. '
            'If already done or contradicted, continue to the next unmet objective. '
            'No repeated input or waiting for further advice. '
            + json.dumps(dict(task=getattr(brief, role), evidence=brief.evidence,
                              navigation=brief.navigation.model_dump() if brief.navigation else None,
                              last_visible_objective=self.objective_context(),
                              test=brief.hypothesis, against=brief.counterexample), ensure_ascii=False)
        )

    def objective_context(self):
        reading = self.objectives.current
        return reading.model_dump(exclude={'frame'}) if reading else None

    def route_context(self):
        """Each registered map has its own origin and scale. Do not combine coordinates across surfaces."""
        if self.maps is None:
            return None
        return dict(last_reading=self.maps.latest(), surfaces=[
            dict(surface=name, visits=surface.itinerary(), reference=surface.destination_label,
                 reference_offset_xy=(surface.destination - surface.marker).round().astype(int).tolist()
                 if surface.destination is not None else None)
            for name, surface in self.maps.snapshot().items()
        ])

    def operator_checkpoint(self, *, persistent=False):
        if not self.history:
            return ''
        current = self.history[-1]
        if self.feedback and self.feedback['source'] == current.time_ns and self.feedback['status'] != 'active':
            return ''
        if self.delivered == current.time_ns and not persistent:
            return ''
        self.delivered = current.time_ns
        note = self.assignment('actor', current)
        if persistent and note:
            note += (
                ' This is the current subtask. Choose the next unmet step on this frame. '
                'Budget motion through inference: when the next turn, doorway or edge is closer than '
                'one observed decision interval of travel, use a finite keys_ms and verify the endpoint. '
                'If several decisions missed a crossing, settle the camera before committing to motion. '
                'Opening a panel does not prove its requested contents were read. Use visible navigation '
                'labels to reach the requested page before leaving it. Report checkpoint=active while '
                'in progress. On visible success, contradiction or danger report observed, contradicted '
                'or unsafe with evidence in summary and pursue the user goal. Immediate safety takes priority.'
            )
        return note

    def acknowledge(self, frame, decision):
        if self.delivered is not None and decision.checkpoint:
            self.feedback = dict(source=self.delivered, frame=frame, status=decision.checkpoint,
                                 evidence=decision.summary)

    def analyze(self, phase, samples, facts, cancel):
        from functions.system_tools import view_image
        selected = playback(samples, self.settings.replay_frames)
        if not selected:
            raise ComputerUseError('Mission review requires recorded frames.')
        if self.scene_observer:
            self.scene_observer.check()
            history = self.scene_observer.history
            if phase == 'observe':
                selected, notes = history.interleave(selected, self.settings.replay_frames)
                facts = dict(facts, interleaved_frames=notes)
            facts = dict(facts, historical_scene_estimates=history.snapshot())
        ids = [n for n,_,_ in selected]
        images = []
        for n,ms,jpeg in selected:
            raise_if_cancel_requested(cancel)
            if phase == 'replay':
                # No arbitrary paths, console or desktop tools from model output.
                path = self.folder/self.run_id/str(self.index)/f'{n}-{ms}.jpg'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(jpeg)
                image = json.loads(view_image(str(path)))
                mime, data = image['mime_type'], image['base64_image']
            else:
                mime, data = 'image/jpeg', base64.b64encode(jpeg).decode('ascii')
            images.append((f'Frame {n}, {ms} ms',mime,data))
        self.objectives.prepend(images, selected)
        context = dict(goal=self.goal,phase=phase,evidence=facts,
                       operator_feedback=self.feedback,
                       maps=self.route_context(),
                       past_rounds=[r.brief.evidence for r in self.retrospectives if r not in self.history],
                       last_visible_objective=self.objective_context(),
                       navigation_memory=prior_navigation(self.history),
                       prior=[r.brief.model_dump(exclude={'navigation'}) for r in self.history],available_frames=ids)
        def check(brief):
            if not set(brief.frames).issubset(ids):
                raise ValueError('Only cite frame numbers in available_frames.')
            if brief.objective and brief.objective.frame not in brief.frames:
                raise ValueError('Cite the frame showing the active objective in frames.')
        def require_reading(schema):
            # Structured Outputs requires an explicit null when a field is unavailable.
            schema['required'] = list(schema['properties'])
            schema['properties']['objective'].pop('default', None)
            schema['properties']['navigation'].pop('default', None)
        started = monotonic()
        if self.activity:
            self.activity.mark('director', 'working', 'replay' if phase == 'replay' else 'thinking', frame=ids[-1])
        client = self.factory()
        try:
            plan = client.structured_review(
                'coordinate_mission', Brief, self.instructions,
                'Cite only the current frame IDs. IDs are local to each round. Assign an observable checkpoint to each role. '
                'Check if prior assignments were carried out and recognize changed states. '
                'A repeated failed test requires a different approach. '
                'Use historical_scene_estimates to spot recurring transitions and prolonged occlusion. '
                'These are sampled hypotheses, never present-state proof. Verify with the supplied images. '
                'Inspect interleaved_frames for brief feedback between decisions. A preceding release '
                'does not establish causation. Seek the exact message and the resulting state. '
                'If the same approach repeatedly returns to the same area, inspect the actual objective '
                'and available travel or interaction options before prescribing another traversal. '
                'Check past_rounds for repeated routes, including reverse traversal. A local reference '
                'is not the objective. Map offsets are per surface, x right and y down. Compare directions '
                'only when orientation is confirmed. Do not subtract pixels from different surfaces. '
                'Record a newly visible tracked objective with its exact on-screen text and indicator. '
                'Retain the last objective as historical evidence until superseded. Once known, navigate '
                'toward it instead of repeatedly opening its description. If a map is visible ask the '
                'operator to record map_view and compare the position before and after a route test. '
                'Pause only when safe continuation needs human intervention. Never claim completion. '
                + ROUTE_INSTRUCTIONS,
                images=images,prompt_text=json.dumps(context,ensure_ascii=False),cancel=cancel,
                validate=check,constrain=require_reading)
            check(plan)
            raise_if_cancel_requested(cancel)
        finally:
            client.close()
        row = Report(phase=phase,profile=self.settings.director_profile,model=self.endpoint.model,
                     time_ns=time_ns(),frame_ids=ids,brief=plan)
        if plan.objective:
            jpeg = save_objective(self.folder/self.run_id, row, selected)
        write_record(self.folder/f'{row.time_ns}-{self.run_id}.json',row)
        if plan.objective:
            self.objectives.record(plan.objective, jpeg)
        self.history.append(row)
        if phase == 'replay':
            self.retrospectives.append(row)
        self.reports.append(row)
        if self.activity:
            self.activity.dispatch(plan, self.objectives.current, round((monotonic()-started)*1000))
        return row

    def _observe(self, batch, facts, signal):
        try:
            self.latest = self.analyze('observe',batch,facts,signal)
            if self.interrupted:
                self.interrupted['recovered_at'] = batch[-1][0]
                self.interrupted = None
        except CancellationRequested as exc:
            if not self.stop.is_set():
                self.error = exc
        except Exception as exc:
            error, recoverable = classify_transport_failure(exc)
            if self.activity:
                self.activity.mark('director', 'failed', 'error', error)
            if recoverable and self.interrupted is None and not signal.is_set():
                self.interrupted = dict(round=self.index+1, source=batch[-1][0], error=error, recovered_at=None)
                self.interruptions.append(self.interrupted)
                self.next_at = 0.
            else:
                self.error = exc

    def lead(self, images, trace, frame_stamp=None):
        """The first assignment must exist before the operator is allowed to choose an input."""
        if self.latest or not images:
            raise ComputerUseError('Initial planning requires a fresh authorized observation.')
        self.observe(images, trace, frame_stamp)
        if self.worker:
            self.worker.join()
        raise_if_cancel_requested(self.cancel)
        if self.error:
            raise ComputerUseError(f'Mission director failed: {self.error}') from self.error
        if self.latest:
            self.next_at = monotonic()+self.settings.director_interval_sec
            self.delivered = None
            return self.latest.brief.action
        if self.interrupted:
            return 'refresh'
        raise ComputerUseError('Mission director did not supply an initial assignment.')

    def observe(self, images, trace, frame_stamp=None, *, attempts=(), controls=()):
        if self.error:
            raise ComputerUseError(f'Mission observer failed: {self.error}') from self.error
        if self.latest and self.latest.brief.action=='pause':
            return 'pause'
        if self.interrupted and frame_stamp is not None and frame_stamp[0] <= self.interrupted['source']:
            return ''
        if images:
            self.clock += 1
            _,mime,data = images[-1]
            if mime not in ('image/jpeg','image/png','image/webp'):
                raise ComputerUseError(f'Unsupported observation: {mime}')
            jpeg = base64.b64decode(data,validate=True)
            if mime!='image/jpeg':
                import cv2
                import numpy as np
                ok, raw = cv2.imencode('.jpg',cv2.imdecode(np.frombuffer(jpeg,np.uint8),cv2.IMREAD_COLOR))
                if not ok:
                    raise ComputerUseError('Cannot encode mission frame')
                jpeg=raw.tobytes()
            if frame_stamp is None:
                sample = (self.clock, round((monotonic()-self.started)*1000), jpeg)
            else:
                sample = (*frame_stamp, jpeg)
                # Keep early decision frames even after the high-rate recorder rolls over.
                self.checkpoints.append(sample)
                if len(self.checkpoints) > self.settings.replay_frames * 2:
                    self.checkpoints = playback(self.checkpoints, self.settings.replay_frames)
            self.recent.append(sample)
        if (images and not (self.worker and self.worker.is_alive()) and monotonic() >= self.next_at
                and (not self.interrupted or self.recent[-1][0] > self.interrupted['source'])):
            self.next_at = monotonic()+self.settings.director_interval_sec
            self.stop = CancellationSignal()
            signal = combine_cancel_sources(self.cancel,self.stop)
            facts = dict(operator_trace=list(trace)[-8:], round=self.index+1,
                         recent_inputs=list(attempts)[-5:], dispatched=list(controls))
            self.worker = Thread(target=self._observe,args=(list(self.recent),facts,signal),daemon=True)
            self.worker.start()
        return self.operator_checkpoint() if frame_stamp is None else ''

    def close(self):
        self.stop.set()
        if self.scene_observer and not self.scene_observer.stop.is_set():
            self.scene_observer.close()
        if self.worker:
            self.worker.join()
            self.worker = None
        self.factory.finish()

    def review(self, episode, row):
        self.close()
        if self.error:
            raise ComputerUseError(f'Mission observer failed: {self.error}') from self.error
        self.index += 1
        samples = list(self.recent)
        facts = {k:row[k] for k in ('round','status','summary','navigation','advisory','goal_verification') if k in row}
        if row.get('review'):
            facts['review']=row['review'].get('debrief')
        samples = replay_samples(episode, samples, self.checkpoints, self.settings.replay_frames, facts)
        if not samples:
            raise ComputerUseError('No evidence available for director replay.')
        result = self.analyze('replay',samples,facts,self.cancel)
        self.reset_round()
        row['director'] = result.model_dump()
        return result.brief.action

    def reset_round(self):
        self.interrupted = None
        self.recent.clear()
        self.checkpoints.clear()
        self.latest = None
        self.next_at = 0.
        self.scene_observer = None

    def finish_round(self, campaign, episode):
        row = campaign.rounds[-1]
        try:
            outcome = self.review(episode, row)
        except CancellationRequested:
            row['director_cancelled'] = True
            if campaign.stop is None:
                campaign.stop = 'cancelled'
            return
        except Exception as exc:
            # Retain the original input receipt and independent verdict on review failure.
            row['director_error'] = f'{type(exc).__name__}: {exc}'
            self.review_failure = row['director_error']
            if campaign.stop is None:
                campaign.stop = 'director_error'
            return
        if outcome == 'pause' and campaign.stop is None:
            campaign.stop = 'director_pause'

    def summary(self):
        return dict(profile=self.settings.director_profile,run=self.run_id,
                    transport_interruptions=self.interruptions, agent=self.factory.summary(),
                    observations=sum(r.phase=='observe' for r in self.reports),
                    replays=sum(r.phase=='replay' for r in self.reports),
                    directory=str(self.folder),error=self.review_failure,objective=self.objective_context(),
                    last=self.reports[-1].model_dump() if self.reports else None)

