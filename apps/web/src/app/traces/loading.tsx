import { LoadingResults } from "@/components/result-states";
import { Card } from "@/components/ui/fields";

export default function Loading() {
  return (
    <>
      <div className="page-heading"><div><h1>Traces</h1></div></div>
      <Card><LoadingResults /></Card>
    </>
  );
}
