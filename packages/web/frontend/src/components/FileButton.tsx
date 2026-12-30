import React, { useRef } from "react";

interface FileButtonProps {
  label: string;
  inputLabel: string;
  onFile: (file: File) => void;
}

export default function FileButton({ label, inputLabel, onFile }: FileButtonProps) {
  const input = useRef<HTMLInputElement>(null);
  return (
    <>
      <button type="button" className="btn" onClick={() => input.current?.click()}>{label}</button>
      <input
        ref={input}
        type="file"
        aria-label={inputLabel}
        accept=".yaml,.yml,.json"
        hidden
        onChange={(event) => {
          const file = event.target.files?.[0];
          // The same file can be chosen again after a fix.
          event.target.value = "";
          if (file) onFile(file);
        }}
      />
    </>
  );
}
