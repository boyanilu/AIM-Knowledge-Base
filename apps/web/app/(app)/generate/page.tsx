import { DemoPage } from "@/components/features/pcd-demo/demo-page";
import { GenerateWorkbench } from "@/components/features/pcd-demo/generate-workbench";

export default function GeneratePage() {
  return (
    <DemoPage kind="generate">
      <GenerateWorkbench />
    </DemoPage>
  );
}
