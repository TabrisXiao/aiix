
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

        operator_representation[astNodeBase::eAdd]="+";
        operator_representation[astNodeBase::eAssign]="=";
        operator_representation[astNodeBase::eMultiply]="*";
        operator_representation[astNodeBase::eDivide]="/";
    }

    void astCppRepresention::indent()
    {
        for (int i = 0; i < curIndent; i++)
            OSpipe << "  ";
    }

    void astCppRepresention::printType(varType_t type){
        OSpipe <<type_context[type]<< " ";
    }

    void astCppRepresention::write(dgl::node *node)
    {
        switch (dynamic_cast<astNodeBase *>(node)->getAstType())
        {
        case astNodeBase::eExprReturn:
            write(dynamic_cast<returnExprNode *>(node));
            break;
        case astNodeBase::eExprNumeric:
            write(dynamic_cast<numericExprNode *>(node));
            break;
        case astNodeBase::eExprCall:
            write(dynamic_cast<callExprNode *>(node));
            break;
        case astNodeBase::eExprVar:
            write(dynamic_cast<variableExprNode *>(node));
            break;
        case astNodeBase::eExprBinOp:
            write(dynamic_cast<binaryExprNode *>(node));
            break;
        case astNodeBase::eExprPrototype:
            write(dynamic_cast<prototypeExprNode *>(node));
            break;
        case astNodeBase::eExprBlock:
            write(dynamic_cast<blockExprNode *>(node));
            break;
        case astNodeBase::eExprVarDecl:
            write(dynamic_cast<varDeclExprNode *>(node));
            break;
        }
    }

    void astCppRepresention::write(numericExprNode *node)
    {
        ENDING();
        OSpipe << node->getValue();
    }

    void astCppRepresention::write(returnExprNode *node)
    {
        ENDING();
        OSpipe << "return";
        if (node->hasLeaf())
        {
            OSpipe << " ";
            write(node->nextLeaf());
        }
    }

    void astCppRepresention::write(variableExprNode *node)
    {
        ENDING();
        OSpipe << node->getId();
    }

    void astCppRepresention::write(varDeclExprNode *node)
    {
        ENDING();
        OSpipe << type_context[node->getType()] << " " << node->getId();
        if(node->getInitialValue()!=nullptr)
        {
            OSpipe << " = ";
            write(node->getInitialValue());
        }
    }

    void astCppRepresention::write(callExprNode *node)
    {
        ENDING();
        OSpipe << node->getCallee() << "(";
        auto leaf = node->nextLeaf();
        while (leaf != nullptr)
        {
            write(leaf);
            leaf = node->nextLeaf();
            if (leaf != nullptr)
                OSpipe << ", ";
        }
        OSpipe << ")";
    }

    void astCppRepresention::write(binaryExprNode *node){
        ENDING();
        write(node->lhs());
        OSpipe << operator_representation[node->getOp()];
        write(node->rhs());
    }

    void astCppRepresention::write(prototypeExprNode *node){
        printType(node->getReturnType());
        OSpipe<<node->getFuncID()<<"(";
        auto vec = dynamic_cast<varDeclExprNode*>(node->nextLeaf());
        while(vec!=nullptr){
            printType(vec->getType());
            OSpipe<<vec->getId();
            vec = dynamic_cast<varDeclExprNode*>(node->nextLeaf());
            if(vec!=nullptr) OSpipe<<", ";
        }
        OSpipe<< ")\n";
        write(node->getBlock());
    }
    void astCppRepresention::write(blockExprNode *node){
        OSpipe<<"{\n";
        auto ptr = node->nextLeaf();
        while(ptr!=nullptr){
            INDENT();
            write(ptr);
            ptr = node->nextLeaf();
        }
        OSpipe<<"}\n";
    }

}

#endif