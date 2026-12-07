import ko from "../copy/ko";
import { PageHead } from "../ui/PageHead";

/** Placeholder: the scorecard is filled in by a later task. */
export function StepReport({ expId }: { expId: string }) {
  return <main className="page" data-exp={expId}><PageHead title={ko.steps[4]} /></main>;
}
