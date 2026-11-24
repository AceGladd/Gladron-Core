import createDOMPurify from "dompurify";

// Monaco and the workspace attach different sanitization hooks.
export default createDOMPurify();
