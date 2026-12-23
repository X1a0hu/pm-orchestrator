import { memo } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

const components: Components = {
  // Agent messages may contain untrusted repository text. Never fetch embedded media.
  img: ({ alt }) => <>{alt}</>,
  a: ({ href, children }) => href && /^https?:\/\//i.test(href)
    ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>
    : <>{children}</>,
  pre: ({ children }) => <pre tabIndex={0} role="region" aria-label="代码块">{children}</pre>,
  table: ({ children }) => <div className="message-table" tabIndex={0} role="region" aria-label="表格">
    <table>{children}</table>
  </div>,
};

export const AgentMessage = memo(function AgentMessage({ text }: { text: string }) {
  return <div className="agent-message">
    <Markdown remarkPlugins={[remarkGfm]} components={components} skipHtml>{text}</Markdown>
  </div>;
});
