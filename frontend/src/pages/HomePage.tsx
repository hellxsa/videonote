/** Home / dashboard: new-job card on top, task list below. */
import { useState } from "react";
import { useNavigate } from "react-router-dom";

import { JobList } from "../components/JobList";
import { NewJobCard } from "../components/NewJobCard";

export function HomePage() {
  const navigate = useNavigate();
  const [listKey, setListKey] = useState(0);

  function handleCreated(jobId: string) {
    // Refresh the list behind the detail page so the new job is at the top
    // when the user comes back.
    setListKey((k) => k + 1);
    navigate(`/jobs/${jobId}`);
  }

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-xl font-semibold">把视频拆成文字、图片与 PPT</h1>
        <p className="mt-1 text-sm text-slate-500">
          传入视频或音频链接，或上传文件；处理完成后可下载转写稿、关键帧、笔记与演示文稿。
        </p>
      </div>
      <NewJobCard onCreated={handleCreated} />
      <section aria-label="任务列表">
        <h2 className="mb-3 text-sm font-medium text-slate-400">我的任务</h2>
        <JobList refreshKey={listKey} />
      </section>
    </div>
  );
}