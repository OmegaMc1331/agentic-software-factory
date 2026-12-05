function isTypeUse(identifier) {
  let node = identifier.parent;
  while (node?.type === "TSQualifiedName") node = node.parent;
  return node?.type === "TSTypeQuery" || node?.type === "TSTypePredicate";
}

function isExported(definition) {
  const declaration = definition.parent ?? definition.node;
  return (
    declaration.type === "ExportNamedDeclaration" ||
    declaration.parent?.type === "ExportNamedDeclaration" ||
    declaration.parent?.type === "ExportDefaultDeclaration"
  );
}

// Oxlint's unused-variable check counts a TS typeof query as use of a
// runtime value. Preserve R21's extra diagnostic for that separate case.
export const runtimeValuesUsedOnlyAsTypes = {
  meta: {
    type: "problem",
    schema: [],
    messages: { onlyType: "'{{name}}' has a runtime declaration but is only used as a type." },
  },
  create(context) {
    return {
      "Program:exit"() {
        for (const scope of context.sourceCode.scopeManager.scopes) {
          for (const variable of scope.variables) {
            const definition = variable.defs[0];
            if (
              !definition ||
              !["Variable", "FunctionName", "ClassName", "Parameter"].includes(definition.type) ||
              isExported(definition)
            )
              continue;
            const reads = variable.references.filter((reference) => reference.isRead());
            if (!reads.length || !reads.every((reference) => isTypeUse(reference.identifier)))
              continue;
            context.report({
              node: definition.name,
              messageId: "onlyType",
              data: { name: variable.name },
            });
          }
        }
      },
    };
  },
};
