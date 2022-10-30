
#ifndef AST_LIB
#define AST_LIB
#include "modules/ast.hpp"

namespace ast
{
    astCppRepresention::astCppRepresention()
    {
        type_context[_module_t] = "module";
        type_context[_value_t] = "value";
        type_context[_number_t] = "double";
        type_context[_string_t] = "std::string";
        type_context[_unknown_t] = "void";

        operator_representation[astNodeBase::eAdd] = "+";
        operator_representation[astNodeBase::eAssign] = "=";
        operator_representation[astNodeBase::eMultiply] = "*";
        operator_representation[astNodeBase::eDivide] = "/";
    }

    void astCppRepresention::indent()
    {
        for (int i = 1; i < curIndent; i++)
            OSpipe << "  ";
    }

    void astCppRepresention::printType(varType_t type)
    {
        OSpipe << type_context[type];
    }

    void astCppRepresention::write(node *node)
    {
        switch (dynamic_cast<astNodeBase *>(node)->getAstKind())
        {
        case astNodeBase::eASTReturn:
            write(dynamic_cast<returnASTNode *>(node));
            break;
        case astNodeBase::eASTNumeric:
            write(dynamic_cast<numericASTNode *>(node));
            break;
        case astNodeBase::eASTCall:
            write(dynamic_cast<callASTNode *>(node));
            break;
        case astNodeBase::eASTVar:
            write(dynamic_cast<variableASTNode *>(node));
            break;
        case astNodeBase::eASTBinOp:
            write(dynamic_cast<binaryASTNode *>(node));
            break;
        case astNodeBase::eASTFuncDecl:
            write(dynamic_cast<funcDeclASTNode *>(node));
            break;
        case astNodeBase::eASTBlock:
            write(dynamic_cast<blockASTNode *>(node));
            break;
        case astNodeBase::eASTVarDecl:
            write(dynamic_cast<varDeclASTNode *>(node));
            break;
        }
    }

    void astCppRepresention::write(numericASTNode *node)
    {
        ENDING();
        OSpipe << node->getValue();
    }

    void astCppRepresention::write(returnASTNode *node)
    {
        INDENT();
        ENDING();
        OSpipe << "return";
        if (node->hasChild())
        {
            OSpipe << " ";
            write(node->nextChild());
        }
    }

    void astCppRepresention::write(variableASTNode *node)
    {
        ENDING();
        OSpipe << node->getId();
    }

    void astCppRepresention::write(varDeclASTNode *node)
    {
        INDENT();
        ENDING();
        printType(node->getType());
        OSpipe << " " << node->getId();
        if (node->hasChild())
        {
            OSpipe << " = ";
            write(node->nextChild());
        }
    }

    void astCppRepresention::write(callASTNode *node)
    {
        INDENT();
        ENDING();
        OSpipe << node->getFuncId() << "(";
        auto child = node->nextChild();
        while (child != nullptr)
        {
            write(child);
            child = node->nextChild();
            if (child != nullptr)
                OSpipe << ", ";
        }
        OSpipe << ")";
    }

    void astCppRepresention::write(binaryASTNode *node)
    {
        ENDING();
        write(node->lhs());
        OSpipe << " " << operator_representation[node->getOp()] << " ";
        write(node->rhs());
    }

    void astCppRepresention::write(prototypeASTNode *node)
    {
        INDENT();
        ENDING();
        printType(node->getReturnType());
        OSpipe << " " << node->getFuncId() << "(";
        auto vec = dynamic_cast<varDeclASTNode *>(node->nextChild());
        while (vec != nullptr)
        {
            printType(vec->getType());
            OSpipe << " " << vec->getId();
            vec = dynamic_cast<varDeclASTNode *>(node->nextChild());
            if (vec != nullptr)
                OSpipe << ", ";
        }
        OSpipe << ")";
    }

    void astCppRepresention::write(funcDeclASTNode *node)
    {
        write(node->getPrototype());
        if (node->hasChild())
            write(node->nextChild());
    }

    void astCppRepresention::write(blockASTNode *node)
    {
        INDENT();
        OSpipe << "{";
        auto ptr = node->nextChild();
        if (ptr == nullptr)
        {
            OSpipe << "}\n";
            return;
        }
        OSpipe << "\n";
        while (ptr != nullptr)
        {
            write(ptr);
            ptr = node->nextChild();
        }
        indent();
        OSpipe << "}\n";
    }

}

#endif