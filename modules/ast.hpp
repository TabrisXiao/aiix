
#ifndef AST_hpp
#define AST_hpp
#include <string>
#include <fstream>
#include <iostream>
#include <unordered_map>
#include <typeinfo>

#include "dgraph/include/dgraph.hpp"
#include "dgraph/include/tree.hpp"
//#include "logging/logging.hpp"

template <typename T>
class optional
{
public:
    optional() = default;
    optional(T a) : value(a) { flag = true; }
    bool hasValue() { return flag; }
    T getValue() { return value; }

private:
    bool flag = 0;
    T value;
};

template <class Base, class T>
T *CRTPRun(Base *p)
{
    auto ptr = dynamic_cast<T *>(p);
    if (ptr != nullptr)
        return ptr;
    return nullptr;
}

template <class Base, class T1, class T2, class... Ts>
auto CRTPRun(Base *p)
{
    auto p1 = tryCast1<Base, T1>(p);
    if (p1 != nullptr)
        return p1;
    else
        return tryCast1<Base, T2, Ts...>(p);
}

namespace ast
{
    enum varType_t
    {
        _module_t,
        _value_t,
        _number_t,
        _string_t,
        _unknown_t
    };

    using namespace mpl;
    class textFile : public value
    {
    public:
        textFile(std::string name) : _file_name(name)
        {
            _file.open(_file_name);
            setReady();
        }
        std::string getLine()
        {
            if (_file.is_open() && _file.good())
                std::getline(_file, str_buff);
            return str_buff;
        }
        std::string _file_name;
        std::fstream _file;
        std::string str_buff;
    };

    struct location
    {
        std::shared_ptr<std::string> filename;
        int line, col;
    };

    class astNodeBase : public dgl::node
    {
    public:
        enum ExprASTKind
        {
            eExprVarDecl,
            eExprReturn,
            eExprNumeric,
            eExprLiteral,
            eExprVar,
            eExprBinOp,
            eExprCall,
            eExprPrint,
            eExprPrototype,
            eExprBlock
        };

        enum ExprOperator
        {
            eAdd,
            eAssign,
            eMultiply,
            eDivide,
        };
        astNodeBase(location &_loc, ExprASTKind type) : loc(_loc), eAstType(type) {}
        ExprASTKind getAstType() { return eAstType; }
        astNodeBase *nextLeaf() { return dynamic_cast<astNodeBase *>(node::nextLeaf()); }
        location loc;
        ExprASTKind eAstType;
    };

    // base object of CRTP for defining ast nodes
    template <typename T>
    class astNode : public astNodeBase
    {
    public:
        astNode<T>() {}
        astNode(location &_loc, ExprASTKind ntype) : astNodeBase(_loc, ntype) {}
        virtual ~astNode() {}
    };

    // node for all variable/function name/id or any keyword;
    class variableExprNode : public astNode<variableExprNode>
    {
    public:
        variableExprNode(location &loc, varType_t vType, std::string id) : astNode<variableExprNode>(loc, eExprVar), varId(id), varType(vType) {}
        varType_t getType() { return varType; }
        std::string getId() { return varId; }
        varType_t varType;
        std::string varId;
    };

    // node for declaring variables
    class varDeclExprNode : public astNode<varDeclExprNode>
    {
    public:
        varDeclExprNode(location &loc, varType_t vType, std::string id, astNodeBase *initial = nullptr) : astNode<varDeclExprNode>(loc, eExprVarDecl), varType(vType), varId(id), initialNode(initial) {}
        varType_t getType() { return varType; }
        std::string getId() { return varId; }
        astNodeBase *getInitialValue() { return initialNode; }
        variableExprNode createVaribleNode()
        {
            return variableExprNode(loc, varType, varId);
        }
        varType_t varType;
        std::string varId;
        astNodeBase *initialNode;
    };

    // node for the numerical values
    class numericExprNode : public astNode<numericExprNode>
    {
    public:
        numericExprNode(location &loc, double val) : astNode<numericExprNode>(loc, eExprNumeric), value(val) {}
        double getValue() { return value; }
        double value = 0;
    };

    // node for string values
    class literalExprNode : public astNode<literalExprNode>
    {
    };

    // return node
    class returnExprNode : public astNode<returnExprNode>
    {
    public:
        returnExprNode(location &loc, astNodeBase *returnNode = nullptr) : astNode<returnExprNode>(loc, eExprReturn)
        {
            if (returnNode != nullptr)
            {
                linkTo(*returnNode);
            }
        }
    };

    // function call node
    class callExprNode : public astNode<callExprNode>
    {
    public:
        callExprNode(location &loc, varType_t returnType, std::string callee)
            : astNode<callExprNode>(loc, eExprCall), _reType(returnType), _callee(callee) {}
        template <typename... ARGS>
        callExprNode(location &loc, varType_t &returnType, std::string callee, ARGS &...args)
            : astNode<callExprNode>(loc, eExprCall), _reType(returnType), _callee(callee)
        {
            // if(sizeof...(ARGS)==0) return;
            linkTo(args...);
        }

        // callExprNode can only accept the variable, number or literal nodes as arguments
        bool isIllegalArgument(astNodeBase &node)
        {
            auto atype = node.getAstType();
            if (atype != eExprNumeric && atype != eExprLiteral && atype != eExprVar)
                return true;
            return false;
        }

        template <typename... ARGS>
        void addArguments(ARGS &...args)
        {
            // todo: add node type checking.
            linkTo(args...);
        }
        varType_t getReturnType() { return _reType; }
        std::string getCallee() { return _callee; }

    private:
        varType_t _reType;
        std::string _callee;
    };

    class binaryExprNode : public astNode<binaryExprNode>
    {
    public:
        binaryExprNode(location &loc, astNodeBase &_lhs0, ExprOperator _op, astNodeBase &_rhs0) : astNode<binaryExprNode>(loc, eExprBinOp), op(_op)
        {
            _lhs = &_lhs0;
            _rhs = &_rhs0;
        }
        astNodeBase *lhs() { return _lhs; }
        astNodeBase *rhs() { return _rhs; }
        ExprOperator getOp() { return op; }

    private:
        astNodeBase *_lhs, *_rhs;
        ExprOperator op;
    };

    class blockExprNode : public astNode<blockExprNode>
    {
    public:
        blockExprNode(location &loc) : astNode<blockExprNode>(loc, eExprBlock) {}
        template <typename... ARGS>
        void addArguments(ARGS &...args)
        {
            // todo: add node type checking.
            linkTo(args...);
        }
    };

    class prototypeExprNode : public astNode<prototypeExprNode>
    {
    public:
        prototypeExprNode(location &loc, varType_t returnType, std::string id) : astNode<prototypeExprNode>(loc, eExprPrototype), _reType(returnType), funcId(id) {}
        template <typename... ARGS>
        void addArguments(ARGS &...args)
        {
            // todo: add node type checking.
            linkTo(args...);
        }
        void addBody(blockExprNode *body) { _body = body; }
        blockExprNode *getBlock() { return _body; }
        blockExprNode *_body = nullptr;
        varType_t getReturnType() { return _reType; }
        std::string getFuncID() { return funcId; }

    private:
        varType_t _reType;
        std::string funcId;
    };

// temprary output stream pipe
#define OSpipe std::cout
    // RAII helper to manage increasing/decreasing the indentation as we traverse
    // the AST
    struct Indent
    {
        Indent(int &level) : level(level) { ++level; }
        ~Indent() { --level; }
        int &level;
    };

    struct endingHelper
    {
        endingHelper(int &byte) : byte(byte) { ++byte; }
        ~endingHelper()
        {
            --byte;
            if (byte == 0)
                OSpipe << ";\n";
        }
        int &byte;
    };

    class astCppRepresention
    {
    public:
        astCppRepresention();
        void write(node *);
        void write(numericExprNode *node);
        void write(returnExprNode *node);
        void write(variableExprNode *node);
        void write(varDeclExprNode *node);
        void write(callExprNode *node);
        void write(binaryExprNode *node);
        void write(prototypeExprNode *node);
        void write(blockExprNode *node);
        void indent();

        void printType(varType_t type);

        std::unordered_map<astNodeBase::ExprOperator, std::string> operator_representation;
        std::unordered_map<varType_t, std::string> type_context;
        int curIndent = 0;
        int recursiveLevel = 0;
    };
// Helper Macro to bump the indentation level and print the leading spaces for
// the current indentations
#define INDENT()              \
    Indent level_(curIndent); \
    indent();

#define ENDING() \
    endingHelper _cppEnder(recursiveLevel);
}

#endif