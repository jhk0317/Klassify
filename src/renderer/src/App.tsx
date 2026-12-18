import { useCallback, useEffect, useRef, useState } from "react";
import { getExperiment, type Experiment } from "./api";
import { CaseRecord } from "./case/CaseRecord";
import { ExperimentList } from "./experiments/ExperimentList";
import { LambdaStatusProvider } from "./lambda/LambdaStatus";
import { useRoute } from "./routes";
import { Settings } from "./settings/Settings";
import { StepModels } from "./step1/StepModels";
import { StepSets } from "./step2/StepSets";
import { StepRun } from "./step3/StepRun";
import { StepReview } from "./step4/StepReview";
import { StepReport } from "./step5/StepReport";
import { EngineBanner } from "./shell/EngineBanner";
import { StepHeader } from "./shell/StepHeader";
import { TopHeader } from "./shell/TopHeader";
import { useEngineState } from "./shell/useEngineState";
import "./styles/app.css";

export default function App() {
  const route = useRoute();
  // Pages ask the engine for data, so they mount only once it is ready (and remount after a restart).
  const ready = useEngineState()?.state === "ready";
  const [experiment, setExperiment] = useState<Experiment | null>(null);

  const seq = useRef(0);
  const expId = route.name === "step" || route.name === "case" ? route.id : null;

  // A failed fetch keeps the last good experiment (its name, open steps and badge); only another experiment clears it.
  const loadExperiment = useCallback(() => {
    const mine = ++seq.current;
    if (!ready || !expId) return setExperiment(null);
    getExperiment(expId)
      .then((e) => mine === seq.current && setExperiment(e))
      .catch(() => mine === seq.current && setExperiment((last) => (last?.id === expId ? last : null)));
  }, [ready, expId]);

  useEffect(() => {
    loadExperiment();
    return () => { seq.current++; };
  }, [route, loadExperiment]);

  // Review counts and readiness change while runs finish, so a step page keeps the header fresh.
  useEffect(() => {
    if (!ready || !expId) return;
    const t = setInterval(loadExperiment, 10_000);
    return () => clearInterval(t);
  }, [ready, expId, route, loadExperiment]);

  return (
    <LambdaStatusProvider enabled={ready}>
      <div className="shell">
        {route.name === "step" || route.name === "case" ? (
          <StepHeader experimentId={route.id} experimentName={experiment?.name} step={route.name === "case" ? 3 : route.step}
            reachable={experiment?.step ?? 1}
            reviewOpen={!!experiment && (experiment.review_total > 0 || experiment.report_ready)}
            reviewCount={experiment?.review_open ?? 0} reportOpen={!!experiment?.report_ready} />
        ) : (
          <TopHeader route={route} />
        )}
        <EngineBanner />
        {ready && route.name === "settings" && <Settings />}
        {ready && route.name === "experiments" && <ExperimentList />}
        {ready && route.name === "step" && route.step === 1 && <StepModels key={route.id} experimentId={route.id} onChange={loadExperiment} />}
        {ready && route.name === "step" && route.step === 2 && <StepSets key={route.id} experimentId={route.id} />}
        {ready && route.name === "step" && route.step === 3 && <StepRun key={route.id} experimentId={route.id} />}
        {ready && route.name === "step" && route.step === 4 && <StepReview key={route.id} expId={route.id} reportReady={!!experiment?.report_ready} onChange={loadExperiment} />}
        {ready && route.name === "step" && route.step === 5 && <StepReport key={route.id} expId={route.id} />}
        {ready && route.name === "case" && <CaseRecord experimentId={route.id} resultId={route.resultId} />}
      </div>
    </LambdaStatusProvider>
  );
}
