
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
    }

    void astCppRepresention::indent()
    {
        for (int i = 0; i < curIndent; i++)
            OSpipe << "  ";
    }

    void astCppRepresention::write(dgl::node *node){
        switch(dynamic_cast<astNodeBase*>(node)->getAstType()){
            case astNodeBase::eExprReturn:
                write(dynamic_cast<returnExprNode*>(node));
                break;
            case astNodeBase::eExprNumeric:
                write(dynamic_cast<numericExprNode*>(node));
                break;
            case astNodeBase::eExprCall:
                write(dynamic_cast<callExprNode*>(node));
                break;
            case astNodeBase::eExprVar:
                write(dynamic_cast<variableExprNode*>(node));
                break;
        }
    }

    void astCppRepresention::write(numericExprNode *node)
    {
        OSpipe << node->getValue();
    }
    void astCppRepresention::write(returnExprNode *node)
    {
        INDENT();
        OSpipe << "return";
        if (node->hasLeaf())
            write(node->nextLeaf());
        else OSpipe << ";";
    }
    void astCppRepresention::write(variableExprNode *node)
    {
        OSpipe << node->getId();
    }
    void astCppRepresention::write(varDeclExprNode *node)
    {
        INDENT();
        OSpipe << type_context[node->getType()]<< " "<<node->getId()<<";"<<std::endl;
    }

    void astCppRepresention::write(callExprNode *node){
        INDENT();
        OSpipe <<node->getCallee()<<"(";
        auto leaf = node->nextLeaf();
        while(leaf!=nullptr){
            write(leaf);
            leaf = node->nextLeaf();
            if(leaf!=nullptr) OSpipe<< ", ";
        }
        OSpipe<< ");\n";
    }
}

#endif