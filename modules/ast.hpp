
#ifndef AST_hpp
#define AST_hpp
#include <string>
#include <fstream>
#include <iostream>
#include <unordered_map>
#include <typeinfo>
#include <stdexcept>

#include "dgraph.hpp"
#include "tree.hpp"
#include "globals/globals.hpp"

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
        enum ASTNodeKind
        {
            eASTVarDecl,
            eASTVar,
            eASTFunc,
            eASTPrototype,
            eASTReturn,
            eASTNumeric,
            eExprLiteral,
            eASTBinOp,
            eASTCall,
            eASTFuncDecl,
            eASTBlock,
        };

        enum binaryOperator
        {
            eAdd,
            eAssign,
            eMultiply,
            eDivide,
        };

        astNodeBase(location &_loc, ASTNodeKind type) : loc(_loc), eAstKind(type) {}

        ASTNodeKind getAstKind() { return eAstKind; }
        location loc;
        ASTNodeKind eAstKind;
    };

    // base object of CRTP for defining ast nodes
    template <typename T>
    class astNode : public astNodeBase
    {
    public:
        astNode<T>() {}
        astNode(location &_loc, ASTNodeKind ntype) : astNodeBase(_loc, ntype) {}
        virtual ~astNode() {}
        virtual bool isLegalChild(astNodeBase &n) { return true; }
        template <typename... Ts>
        bool isLegal(Ts &...ts)
        {
            (isLegalChild(ts) && ...);
            return true;
        }
        template <typename... Ns>
        void addChild(Ns &...args)
        {
            if (isLegal(args...))
                node::addChild(args...);
            else
                throw std::invalid_argument("Child node type is invalid.");
        }
    };

    // node for all variable/function name/id or any keyword;
    class variableASTNode : public astNode<variableASTNode>
    {
    public:
        variableASTNode(location &loc, varType_t vType, std::string id) : astNode<variableASTNode>(loc, eASTVar), varId(id), varType(vType)
        {
        }
        bool isLegalChild(astNodeBase &n) override final
        {
            return false;
        }
        varType_t getType() { return varType; }
        std::string getId() { return varId; }
        varType_t varType;
        std::string varId;
    };

    // node for declaring variables
    class varDeclASTNode : public astNode<varDeclASTNode>
    {
    public:
        varDeclASTNode(location &loc, varType_t vType, std::string id, astNodeBase *initial = nullptr) : astNode<varDeclASTNode>(loc, eASTVarDecl), varType(vType), varId(id)
        {
            if (initial != nullptr)
                addChild(*initial);
        }
        bool isLegalChild(astNodeBase &n)
        {
            return true;
        }
        varType_t getType() { return varType; }
        std::string getId() { return varId; }
        varType_t varType;
        std::string varId;
    };

    // function call node
    class callASTNode : public astNode<callASTNode>
    {
    public:
        callASTNode(location &loc, varType_t returnType, std::string callee)
            : astNode<callASTNode>(loc, eASTCall), _reType(returnType), _callee(callee) {}
        varType_t getReturnType() { return _reType; }
        std::string getFuncId() { return _callee; }
        bool isLegalChild(astNodeBase &n) override final
        {
            return true;
        }

    private:
        varType_t _reType;
        std::string _callee;
    };

    // block node
    class blockASTNode : public astNode<blockASTNode>
    {
    public:
        blockASTNode(location &loc) : astNode<blockASTNode>(loc, eASTBlock) {}
    };

    // function prototype
    class prototypeASTNode : public astNode<prototypeASTNode>
    {
    public:
        prototypeASTNode(location &loc, varType_t vType, std::string id) : astNode<prototypeASTNode>(loc, eASTPrototype), funcId(id), valueType(vType) {}
        template <typename T>
        bool isLegalChild(astNodeBase &n)
        {
            return true;
        }
        varType_t getReturnType() { return valueType; }
        std::string getFuncId() { return funcId; }
        varType_t valueType;
        std::string funcId;
    };

    class funcDeclASTNode : public astNode<funcDeclASTNode>
    {
    public:
        funcDeclASTNode(location &loc, varType_t returnType, std::string id) : astNode<funcDeclASTNode>(loc, eASTFuncDecl), _proto(loc, returnType, id) {}
        bool isLegalChild(astNodeBase &n) override final
        {
            std::cout<<" isLegalChild "<<std::endl;
            RUNTIME_ERROR(n.getAstKind() != astNodeBase::eASTBlock, "funcDeclASTNode only accept bodyASTNode as child!");
            return true;
        }
        void addBody(blockASTNode *body)
        {
            isLegalChild(*body);
            _body = body;
            addChild(*body);
        }
        blockASTNode *getBlock() { return _body; }
        prototypeASTNode *getPrototype() { return &_proto; }
        varType_t getReturnType() { return _proto.getReturnType(); }
        std::string getFuncID() { return _proto.getFuncId(); }

    private:
        prototypeASTNode _proto;
        blockASTNode *_body = nullptr;
    };

    // node for the numerical values
    class numericASTNode : public astNode<numericASTNode>
    {
    public:
        numericASTNode(location &loc, double val) : astNode<numericASTNode>(loc, eASTNumeric), value(val) {}
        double getValue() { return value; }
        double value = 0;
    };

    // node for string values
    class literalExprNode : public astNode<literalExprNode>
    {
    };

    // return node
    class returnASTNode : public astNode<returnASTNode>
    {
    public:
        returnASTNode(location &loc, astNodeBase *returnNode = nullptr) : astNode<returnASTNode>(loc, eASTReturn)
        {
            if (returnNode != nullptr)
            {
                addChild(*returnNode);
            }
        }
    };

    class binaryASTNode : public astNode<binaryASTNode>
    {
    public:
        binaryASTNode(location &loc, astNodeBase &_lhs0, binaryOperator _op, astNodeBase &_rhs0) : astNode<binaryASTNode>(loc, eASTBinOp), op(_op)
        {
            _lhs = &_lhs0;
            _rhs = &_rhs0;
        }
        astNodeBase *lhs() { return _lhs; }
        astNodeBase *rhs() { return _rhs; }
        binaryOperator getOp() { return op; }

    private:
        astNodeBase *_lhs, *_rhs;
        binaryOperator op;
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
        void write(numericASTNode *node);
        void write(returnASTNode *node);
        void write(variableASTNode *node);
        void write(varDeclASTNode *node);
        void write(callASTNode *node);
        void write(binaryASTNode *node);
        void write(funcDeclASTNode *node);
        void write(blockASTNode *node);
        void write(prototypeASTNode *node);
        void indent();

        void printType(varType_t type);

        std::unordered_map<astNodeBase::binaryOperator, std::string> operator_representation;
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