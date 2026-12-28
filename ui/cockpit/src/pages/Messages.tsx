export function Messages() {
  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      {/* Header matching Figma messages-screenshot.png */}
      <div className="flex flex-wrap items-start justify-between gap-[12px]">
        <div className="flex flex-col gap-[5px]">
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31] sm:text-[36px] sm:leading-[44px]">
            Messages
          </h1>
          <p className="text-[15px] font-normal leading-[21px] text-[#536075]">
            Keep commercial and pricing conversations close to the decisions they support.
          </p>
        </div>

        <button
          type="button"
          disabled
          title="Messaging backend is not connected"
          className="cursor-not-allowed rounded-[8px] border-0 bg-[#3b4db6]/45 px-[14px] py-[9px] text-[13px] font-semibold leading-[19px] text-white"
        >
          New message (unavailable)
        </button>
      </div>

      {/* Microsoft Teams integration banner matching Figma messages-screenshot.png */}
      <div className="flex flex-wrap items-center justify-between gap-[14px] rounded-[12px] border border-solid border-[#e2e7f0] bg-[#f2f4ff] px-[20px] py-[16px]">
        <div className="flex min-w-0 flex-1 flex-col gap-[3px]">
          <p className="text-[14px] font-semibold leading-[20px] text-[#171e31]">
            Microsoft Teams
          </p>
          <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
            Planned integration: link Teams channels to this workspace and open linked threads. No messaging backend is connected in this release.
          </p>
        </div>
        <span className="inline-flex shrink-0 items-center rounded-full bg-[#e9edff] px-[10px] py-[4px] text-[11px] font-semibold leading-[16px] text-[#293d9e]">
          Not connected
        </span>
      </div>

      {/* Two-pane visual layout matching Figma messages-screenshot.png — NO fabricated threads */}
      <section className="grid min-h-[440px] grid-cols-1 overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white lg:grid-cols-[310px_1fr]">
        {/* Left conversations list pane */}
        <div className="flex flex-col border-0 border-b border-solid border-[#e2e7f0] lg:border-r lg:border-b-0">
          <div className="border-0 border-b border-solid border-[#e2e7f0] px-[20px] py-[16px]">
            <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">
              Conversations
            </h2>
            <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
              Workspace messages · visual preview only
            </p>
          </div>
          <div className="flex flex-1 flex-col items-start justify-center gap-[6px] px-[20px] py-[28px]">
            <p className="text-[13px] font-semibold text-[#171e31]">No conversations available</p>
            <p className="text-[12px] leading-[18px] text-[#536075]">
              No messaging API or Teams connector is configured. Sample threads and participants are intentionally omitted.
            </p>
          </div>
        </div>

        {/* Right thread pane */}
        <div className="flex flex-col">
          <div className="border-0 border-b border-solid border-[#e2e7f0] px-[22px] py-[16px]">
            <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">
              No thread selected
            </h2>
            <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
              Messaging backend disconnected
            </p>
          </div>

          <div className="flex flex-1 flex-col items-center justify-center gap-[6px] px-[24px] py-[40px] text-center">
            <span className="rounded-full bg-[#edf1f6] px-[10px] py-[4px] text-[11px] font-semibold text-[#536075]">
              Visual shell only
            </span>
            <p className="mt-[6px] text-[15px] font-semibold text-[#171e31]">
              Live messaging is not yet connected
            </p>
            <p className="max-w-[440px] text-[13px] leading-[19px] text-[#536075]">
              When a messaging service or Microsoft Teams integration is added to the backend, linked threads and replies will appear here. No messages can be composed or sent in this release.
            </p>
          </div>

          {/* Disabled composer matching Figma layout */}
          <div className="flex items-center gap-[10px] border-0 border-t border-solid border-[#e2e7f0] bg-[#f9fafc] px-[20px] py-[14px]">
            <input
              type="text"
              disabled
              placeholder="Messaging is not connected — replies are disabled"
              aria-label="Reply input (disabled)"
              className="min-w-0 flex-1 cursor-not-allowed rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[9px] text-[13px] text-[#68748a] placeholder:text-[#68748a] opacity-70"
            />
            <button
              type="button"
              disabled
              title="Sending messages is not supported — no messaging backend is connected"
              className="shrink-0 cursor-not-allowed rounded-[8px] border-0 bg-[#3b4db6]/45 px-[16px] py-[9px] text-[13px] font-semibold leading-[19px] text-white"
            >
              Send
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}
