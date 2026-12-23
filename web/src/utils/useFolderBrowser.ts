import { useEffect, useState } from "react";
import { ApiError, browseWorkspaces } from "../api/client";
import type { WorkspaceBrowseResponse } from "../types/api";
import { splitFolder } from "./folders";

interface Visit {
  path: string;
  back?: boolean;
  saved?: boolean;
  newName?: string;
}

interface ReadError {
  visit: Visit;
  message: string;
  missing: boolean;
}

function prepareNew(path: string): Visit {
  const {parent, name} = splitFolder(path);
  return {path: parent, newName: name};
}

export function useFolderBrowser(initialPath: string, initialCreate: boolean) {
  const [folder, setFolder] = useState<WorkspaceBrowseResponse>();
  const [history, setHistory] = useState<string[]>([]);
  const [pending, setPending] = useState<Visit | null>(() => initialCreate ? prepareNew(initialPath) : {path: initialPath});
  const [problem, setProblem] = useState<ReadError | null>(null);
  const [query, setQuery] = useState("");
  const [address, setAddress] = useState<string | null>(null);
  const [newName, setNewName] = useState<string | null>(null);

  // Only a successful read changes the selection and navigation history. A typed
  // path is a draft until the user explicitly asks to open it.
  useEffect(() => {
    if (!pending) return;
    const controller = new AbortController();
    const {signal} = controller;
    browseWorkspaces(pending.path || undefined, signal).then(result => {
      if (signal.aborted) return;
      // A saved path is canonical. Do not follow a replacement symlink or
      // offer to recreate a missing volume as a new, empty workspace.
      if (pending.saved && result.current_path !== pending.path) {
        throw new Error("目录位置已变化，请刷新工作区列表。");
      }
      setFolder(result);
      setHistory(previous => {
        const stack = pending.back ? previous.slice(0, -1) : previous;
        return stack.at(-1) === result.current_path ? stack : [...stack, result.current_path];
      });
      setNewName(pending.newName ?? null);
      setPending(null);
    }).catch(error => {
      if (signal.aborted) return;
      const missing = error instanceof ApiError && error.status === 400 && error.message.startsWith("目录不存在");
      let message = error instanceof Error ? error.message : "无法读取文件夹";
      if (missing) message = pending.newName === undefined ? "找不到这个文件夹" : "请先选择一个已存在的上级目录";
      setProblem({visit: pending, message, missing: missing && !pending.saved && pending.newName === undefined});
      setPending(null);
    });
    return () => controller.abort();
  }, [pending]);

  function reset() {
    setPending(null);
    setProblem(null);
    setAddress(null);
    setNewName(null);
    setQuery("");
  }
  function visit(next: Visit) {
    reset();
    setPending(next);
  }
  function open(path: string) { visit({path}); }
  function openSaved(path: string) { visit({path, saved: true}); }
  function edit() {
    const path = problem?.visit.path ?? pending?.path ?? folder?.current_path ?? initialPath;
    reset();
    setAddress(path);
  }
  const previous = history.at(-2);
  const back = (problem || pending) && folder ? reset : previous ? () => visit({path: previous, back: true, saved: true}) : undefined;
  return {folder, pending, problem, query, setQuery, address, setAddress, newName, setNewName, open, openSaved, edit, back,
    retry: () => { if (problem) visit(problem.visit); },
    propose: () => { if (problem?.missing) visit(prepareNew(problem.visit.path)); }};
}
