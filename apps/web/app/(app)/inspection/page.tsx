import { DemoPage } from "@/components/features/pcd-demo/demo-page";
import { InspectionWorkbench } from "@/components/features/pcd-demo/inspection-workbench";

export default function InspectionPage() {
  return (
    <DemoPage kind="inspection">
      <InspectionWorkbench />
    </DemoPage>
  );
}
